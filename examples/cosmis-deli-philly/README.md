# Cosmi's Deli (South Philadelphia) Starter Study

This bundled public-data case study ships with `legends-geogrid v0.3.3` so you can explore every interactive view and the 30-layer vector-hex PDF report without API keys or spend.

## Study summary

| Field | Value |
| --- | --- |
| Business | Cosmi's Deli, 1501 S 8th St, Philadelphia, PA 19147 |
| Footprint | 6.0-mile radius, 0.5-mile uniform radial hexagonal honeycomb (`hex_radius`) |
| Radial hex origins | 513 pins (100% full circular coverage, zero water pins dropped) |
| Queries (depth 30) | `sandwich shop`, `hoagie`, `cheesesteak` (1,539 shared observations) |
| Observed field | 1,179 distinct Google Business Profiles |
| Campaigns | 4 grounded agent campaign plans + 5 avoid zones (including cosmetic geographic highlights for New Jersey across the Delaware River and the Point Breeze / PES Refinery industrial tract) |
| Keyword stuffing | All 258 `#1` winners audited (`Pending 0`): 15 corroborated discrepancies, 173 websites captured, GBP storefront photos/logos, and 258/258 official keyless Google Maps Street View links |
| Vector PDF report | [`report/report.pdf`](report/report.pdf) (5 pages, 30-layer marching-squares topography + full circular Local Leaders hex grid) |

## Regenerate the PDF report locally

```sh
python tools/report_builder.py --hex-study src/data/cosmis-deli-philly-study.json --pdf examples/cosmis-deli-philly/report/report.pdf --overwrite
```
