# RateCurve

India debt market information site: https://ratecurve.in

- `public/` is the website (this folder is what gets published).
- `public/data/` holds the numbers the page shows. `auctions.json` and `notices.json` are updated by the robot; `rates.json` is updated by hand after each RBI policy decision.
- `scripts/update_rbi.py` reads RBI press releases.
- `.github/workflows/update-rbi.yml` runs the robot on a schedule.
- `wrangler.jsonc` tells Cloudflare to publish the `public/` folder.

Contact: desk@ratecurve.in
