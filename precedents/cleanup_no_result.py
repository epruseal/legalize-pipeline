"""One-time migration: move no-result precedent XMLs into the negative cache.

Scans ``.cache/precedent/*.xml`` and deletes each file whose root tag is not
``PrecService``. If the file is a no-result response (``<Law>일치하는 판례가
없습니다...</Law>``), the ID is appended to the negative cache file. The ID of
another response is not appended, so that a fetch can request it again (#208).

Usage (from legalize-pipeline root):
    python -m precedents.cleanup_no_result           # apply
    python -m precedents.cleanup_no_result --dry-run # report only
"""

import argparse
import logging
from xml.etree import ElementTree

from core.http import _redact_key
from core.xml import parse_xml

from . import cache
from .api_client import is_no_result
from .config import LAW_API_KEY, PREC_CACHE_DIR

logger = logging.getLogger(__name__)


def run(dry_run: bool = False) -> dict:
    xml_files = sorted(PREC_CACHE_DIR.glob("*.xml"))
    total = len(xml_files)
    logger.info(f"Scanning {total} cached XML files in {PREC_CACHE_DIR}")

    existing_no_result = cache.load_no_result_ids()
    migrated = 0
    removed = 0
    kept = 0
    parse_errors = 0

    for i, path in enumerate(xml_files, 1):
        name = _redact_key(path.name, LAW_API_KEY)
        try:
            root, _raw = parse_xml(path.read_bytes(), context=f"precedent cache {name}")
        except ElementTree.ParseError as e:
            logger.warning(f"Parse error on {name}: {e}")
            parse_errors += 1
            continue

        if root.tag == "PrecService":
            kept += 1
        else:
            prec_id = path.stem
            no_result = is_no_result(root)
            if no_result:
                migrated += 1
            else:
                logger.warning(f"Not a precedent and not a no-result response: {name}")
                removed += 1
            if not dry_run:
                if no_result and prec_id not in existing_no_result:
                    cache.add_no_result_id(prec_id)
                    existing_no_result.add(prec_id)
                path.unlink()

        if i % 10000 == 0:
            logger.info(f"Progress: {i}/{total} (migrated={migrated}, removed={removed}, kept={kept})")

    stats = {
        "total": total,
        "kept": kept,
        "migrated": migrated,
        "removed": removed,
        "parse_errors": parse_errors,
    }
    logger.info(f"Cleanup done ({'DRY-RUN' if dry_run else 'APPLIED'}): {stats}")
    return stats


def main() -> None:
    parser = argparse.ArgumentParser(description="Migrate no-result precedent XMLs to negative cache")
    parser.add_argument("--dry-run", action="store_true", help="Report without modifying files")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    run(dry_run=args.dry_run)


if __name__ == "__main__":
    main()
