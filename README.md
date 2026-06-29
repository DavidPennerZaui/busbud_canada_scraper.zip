# Busbud Canada route-company extractor

This is a Python scraper for public Busbud route pages. It discovers route pages, extracts the bus companies shown on each route page, and exports CSVs you can use for sales research.

## Install

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Fast test run

This starts from Busbud's Canada page and grabs the route links it can see there.

```bash
python busbud_canada_route_companies.py \
  --mode country \
  --max-routes 50 \
  --delay 2 \
  --only-with-companies
```

## Bigger crawl

This starts from Busbud's route sitemap index. It is broader and can be slow. Start with a small cap, validate the CSV, then increase.

```bash
python busbud_canada_route_companies.py \
  --mode sitemap \
  --max-routes 1000 \
  --limit-sitemaps 10 \
  --delay 2 \
  --only-with-companies \
  --user-agent "ZauiRouteResearchBot/0.1 (+contact: your-email@example.com)"
```

Once validated, remove `--limit-sitemaps` and raise `--max-routes` gradually.

## Outputs

The script writes three files to `busbud_canada_output/`:

- `routes.csv`: one row per route, with a semicolon-separated company list.
- `company_routes.csv`: one row per company-route pair.
- `companies.csv`: aggregated company list with route counts and example routes.

## Notes

- Busbud route pages change frequently, so this script is intentionally defensive and uses multiple extraction methods.
- For production-grade, real-time inventory or pricing, you should ask Busbud about their partner API rather than scraping public pages.
- Use a clear user-agent, keep `--delay` at 1.5–3 seconds or higher, and cache results.
