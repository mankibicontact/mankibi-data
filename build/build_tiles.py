#!/usr/bin/env python3
"""
Mankibi limit tiles: the OpenStreetMap data a route check needs, cut into small tiles of 0.1 degree.

For each area of build/areas.json: download the Geofabrik extract and its boundary, keep only what can stop a
heavy vehicle (height, width, length, weight and axle-load limits on roads and on points, time or vehicle
conditions, tunnels, covered roads, bridges, road widths, road works, railway bridges), and write one small JSON
file per tile with data, plus manifest.json: the tiles each area covers completely (so the app knows where an
empty tile means "nothing mapped" and where it must ask another source) and the date of the data.

Tile t/<la>/<lo>.json for the square [la/10, (la+1)/10] x [lo/10, (lo+1)/10] (latitude, longitude), with
  "w": roads   [id, {tags}, [[lat, lon] first, middle, last]]   in every tile the road passes through
  "n": points  [id, lat, lon, {tags}]                            barriers and signs with a limit
  "x": nearby  [id, {tags}, [[lat, lon], ...]]                   railway bridges and road works, with their shape

Usage: python3 build/build_tiles.py --out site build/areas.json
Author: Mehdi Houjami. Code: MPL-2.0. Data: (c) OpenStreetMap contributors, ODbL 1.0.
"""
import argparse, datetime, json, math, os, re, subprocess, sys, urllib.request
import osmium
from shapely.geometry import Polygon, box
from shapely.ops import unary_union
from shapely.prepared import prep

GRID = 10  # tiles per degree
LIMITS = ['maxheight', 'maxheight:physical', 'maxwidth', 'maxwidth:physical', 'maxlength', 'maxweight', 'maxweight:hgv', 'maxaxleload']
COND = [k + ':conditional' for k in ['hgv', 'goods', 'motor_vehicle', 'vehicle', 'access', 'maxweight', 'maxweight:hgv', 'maxheight', 'maxlength', 'maxwidth', 'maxaxleload']]
WAY_KEYS = LIMITS + COND + ['width', 'est_width', 'tunnel', 'bridge']
KEEP = set(WAY_KEYS + ['covered', 'highway', 'railway', 'name', 'ref'])
NODE_KEY = re.compile(r'^max(height|width|weight|axleload)')
NOT_TRUCK = {'footway', 'path', 'cycleway', 'pedestrian', 'steps', 'bridleway', 'corridor', 'platform', 'proposed',
             'abandoned', 'elevator', 'via_ferrata', 'raceway', 'bus_stop', 'emergency_bay', 'rest_area', 'services'}


def key(lat, lon):
    return f'{math.floor(lat * GRID)}_{math.floor(lon * GRID)}'


def keys_of_line(pts):
    """Every tile a line passes through (points sampled every 0.02 degree along each segment)."""
    out = {key(*pts[0])}
    for (a, b), (c, d) in zip(pts, pts[1:]):
        n = max(1, math.ceil(max(abs(c - a), abs(d - b)) / 0.02))
        for i in range(1, n + 1):
            out.add(key(a + (c - a) * i / n, b + (d - b) * i / n))
    return out


def relevant(tags):
    if any(k in tags for k in LIMITS + COND + ['width', 'est_width']):
        return True
    if tags.get('tunnel', 'no') != 'no' or tags.get('covered') == 'yes' or tags.get('bridge', 'no') != 'no':
        return True
    return False


class Collect(osmium.SimpleHandler):
    def __init__(self, tiles):
        super().__init__()
        self.tiles, self.counts = tiles, {'w': 0, 'n': 0, 'x': 0}

    def add(self, k, kind, rec):
        self.tiles.setdefault(k, {'w': {}, 'n': {}, 'x': {}})[kind][rec[0]] = rec

    def node(self, n):
        tags = {t.k: t.v for t in n.tags if NODE_KEY.match(t.k) or t.k in ('name', 'barrier')}
        if not any(NODE_KEY.match(k) for k in tags):
            return
        lat, lon = round(n.location.lat, 6), round(n.location.lon, 6)
        self.add(key(lat, lon), 'n', [n.id, lat, lon, tags])
        self.counts['n'] += 1

    def way(self, w):
        tags = {t.k: t.v for t in w.tags}
        hw, rail = tags.get('highway'), tags.get('railway')
        if hw == 'construction':
            kind = 'x'
        elif hw and hw not in NOT_TRUCK and relevant(tags):
            kind = 'w'
        elif rail and not hw and tags.get('bridge', 'no') != 'no':
            kind = 'x'
        else:
            return
        try:
            pts = [(round(nd.lat, 6), round(nd.lon, 6)) for nd in w.nodes]
        except osmium.InvalidLocationError:
            return
        if len(pts) < 2:
            return
        kept = {k: v for k, v in tags.items() if k in KEEP}
        if kind == 'w':
            rec = [w.id, kept, [list(pts[0]), list(pts[len(pts) // 2]), list(pts[-1])]]
        else:
            step = max(1, len(pts) // 60)
            shape = pts[::step] + ([pts[-1]] if (len(pts) - 1) % step else [])
            rec = [w.id, kept, [list(p) for p in shape]]
        for k in keys_of_line(pts):
            self.add(k, kind, rec)
        self.counts[kind] += 1


def read_poly(path):
    """Geofabrik .poly boundary: rings of 'lon lat' lines; a ring whose name starts with '!' is a hole."""
    rings, holes, cur, name = [], [], None, None
    with open(path) as f:
        lines = [l.strip() for l in f][1:]
    for l in lines:
        if not l:
            continue
        if cur is None:
            if l == 'END':
                break
            cur, name = [], l
        elif l == 'END':
            (holes if name.startswith('!') else rings).append(Polygon(cur))
            cur = None
        else:
            x, y = l.split()[:2]
            cur.append((float(x), float(y)))
    shape = unary_union(rings)
    for h in holes:
        shape = shape.difference(h)
    return shape


def covered_keys(shape):
    """Tiles that lie completely inside the area: there, an empty tile really means nothing is mapped."""
    p = prep(shape)
    minx, miny, maxx, maxy = shape.bounds
    out = []
    for la in range(math.floor(miny * GRID), math.ceil(maxy * GRID)):
        for lo in range(math.floor(minx * GRID), math.ceil(maxx * GRID)):
            if p.contains(box(lo / GRID, la / GRID, (lo + 1) / GRID, (la + 1) / GRID)):
                out.append(f'{la}_{lo}')
    return out


def fetch(url, dest):
    if os.path.exists(url):  # a local file, for tests
        return url
    print(f'  download {url}', flush=True)
    # Geofabrik sometimes refuses or drops a download for a while: retry any error, two minutes apart, for up to an hour.
    subprocess.run(['curl', '-fsSL', '--connect-timeout', '30', '--retry', '30', '--retry-all-errors', '--retry-delay', '120',
                    '--retry-max-time', '3600', '-o', dest, url], check=True)
    return dest


def osm_date(pbf):
    r = subprocess.run(['osmium', 'fileinfo', '-g', 'header.option.osmosis_replication_timestamp', pbf], capture_output=True, text=True)
    return r.stdout.strip() or None


def build_area(area, out, work):
    print(f"== {area['name']}", flush=True)
    pbf = fetch(area['pbf'], os.path.join(work, area['id'] + '.osm.pbf'))
    poly = fetch(area['poly'], os.path.join(work, area['id'] + '.poly'))
    date = osm_date(pbf)
    flt = os.path.join(work, area['id'] + '-limits.osm.pbf')
    exprs = [f'w/{k}' for k in WAY_KEYS] + ['w/covered=yes', 'w/highway=construction'] + \
            [f'n/{k}' for k in ['maxheight', 'maxheight:physical', 'maxwidth', 'maxwidth:physical', 'maxweight', 'maxweight:hgv', 'maxaxleload']]
    subprocess.run(['osmium', 'tags-filter', '--overwrite', '-o', flt, pbf] + exprs, check=True)
    if pbf.startswith(work):
        os.remove(pbf)  # the full extract is large: keep only the filtered file
    tiles = {}
    h = Collect(tiles)
    h.apply_file(flt, locations=True)
    print(f"  roads {h.counts['w']}, points {h.counts['n']}, nearby {h.counts['x']}, tiles {len(tiles)}", flush=True)
    for k, t in tiles.items():
        la, lo = k.split('_')
        d = os.path.join(out, 't', la)
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, lo + '.json')
        if os.path.exists(path):  # a tile on the border of two areas: merge both extracts
            old = json.load(open(path))
            for kind in ('w', 'n', 'x'):
                for rec in old.get(kind, []):
                    t[kind].setdefault(rec[0], rec)
        json.dump({kind: list(t[kind].values()) for kind in ('w', 'n', 'x') if t[kind]}, open(path, 'w'), separators=(',', ':'), ensure_ascii=False)
    cov = covered_keys(read_poly(poly))
    return {'id': area['id'], 'name': area['name'], 'date': date, 'covered': cov}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--out', default='site')
    ap.add_argument('--work', default='work')
    ap.add_argument('areas')
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    os.makedirs(a.work, exist_ok=True)
    areas = json.load(open(a.areas))
    done = [build_area(x, a.out, a.work) for x in areas]
    data = sorted(f"{p}_{f[:-5]}" for p in os.listdir(os.path.join(a.out, 't')) for f in os.listdir(os.path.join(a.out, 't', p)))
    manifest = {'v': 1, 'grid': 1 / GRID, 'built': datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
                'date': min((x['date'] for x in done if x['date']), default=None), 'areas': done, 'data': data,
                'license': 'Data (c) OpenStreetMap contributors, ODbL 1.0, https://www.openstreetmap.org/copyright'}
    json.dump(manifest, open(os.path.join(a.out, 'manifest.json'), 'w'), separators=(',', ':'))
    size = sum(os.path.getsize(os.path.join(r, f)) for r, _, fs in os.walk(a.out) for f in fs)
    print(f'manifest: {len(data)} tiles with data, {sum(len(x["covered"]) for x in done)} covered, {size / 1e6:.1f} MB in all')


if __name__ == '__main__':
    main()
