# Mankibi limit tiles

Open tiles of the OpenStreetMap data that can stop a heavy or oversized vehicle, rebuilt every night and published at **https://mankibicontact.github.io/mankibi-data/** for the [Mankibi](https://mankibi.onrender.com/) route checker.

- `build/areas.json`: the areas built (Geofabrik extract and boundary of each).
- `build/build_tiles.py`: downloads each extract, keeps the limits with `osmium tags-filter`, cuts them into tiles of 0.1 degree and writes `manifest.json`.
- `.github/workflows/tiles.yml`: runs the build every night at 02:17 UTC and publishes the result on GitHub Pages.

To add a country, add its Geofabrik extract and `.poly` boundary to `build/areas.json`.

Data © OpenStreetMap contributors, ODbL 1.0. Code by Mehdi Houjami, MPL-2.0.
