"""Fixed list of published admrule serials that the source and the cache both lack.

The daily update exempts these serials from the published detail check only while
their detail XML is absent from the cache. It does not call the source for them.
The Git publication history keeps their revisions. A cached detail still gets the
original publication comparison. This is an explicit list, not a general rule.
Any other absent published serial is refetched and rejected as before.

Evidence (issue 29):
- Observation: https://github.com/epruseal/legalize-pipeline/issues/29#issuecomment-7752486574
  The source returns an HTML page for the first three serials and NoResult for the rest.
- User decision: https://github.com/epruseal/legalize-pipeline/issues/29#issuecomment-7752498863
"""

SOURCE_ABSENT_PUBLISHED_SERIALS = frozenset({
    "2000000002205",
    "2100000001014",
    "2100000001016",
    "2100000225900",
    "2100000236740",
    "2100000244186",
    "2100000256022",
    "2100000265358",
    "2100000277812",
    "2100000277934",
    "2100000277960",
    "2100000279712",
    "2100000279728",
    "2100000279756",
    "2100000280320",
    "2200000106139",
    "2200000107953",
    "3507",
})
