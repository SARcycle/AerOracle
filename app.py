"""
AerOracle web front end (Dash).

Development:  python app.py                      (http://127.0.0.1:8050)
Production:   gunicorn app:server --workers 1 --threads 8 --timeout 600 --bind 127.0.0.1:8050
"""
import base64
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import traceback
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, quote, urlparse

import dash
import dash_bootstrap_components as dbc
import flask
import numpy as np
import polars as pl
import requests
from dash import ALL, MATCH, Input, Output, State, dcc, html

import assets
import config
import parameters
import plot_interactive
import shade
import speedcalculation
import tcx_writer
import tunnels_bridges
import utilities
import weather

APP_DIR = Path(__file__).parent
WORK_DIR = Path(tempfile.gettempdir()) / 'aeroracle-results'  # One sub folder per analysis, holding the processed TCX/GPX/FIT
                                                             # (not config.TEMP_DIR: everything in here is deleted after WORK_RETENTION_S)
WORK_RETENTION_S = 30 * 60   # Processed files are deleted after 30 min (legal notice: within 60 min)
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
ANALYSIS_SLOTS = threading.BoundedSemaphore(2)  # Concurrent analyses: CPU-bound, one per core (2 cores)
RWGPS_URL = re.compile(r'ridewithgps\.com/(routes|trips)/(\d+)')
PRR_PER_CRR = 8 * 416.925  # Rolling resistance power [W] at 8 m/s per unit Crr (bicyclerollingresistance.com)

# Example route ("Try a sample route"), bundled with its stored weather: no RideWithGPS or weather API calls
EXAMPLE_ROUTE = APP_DIR / 'examples' / 'tdf2022_stage12.json'
EXAMPLE_WEATHER = APP_DIR / 'examples' / 'tdf2022_stage12_weather.json'
EXAMPLE_START = datetime(2022, 7, 14, 12, 15)

CORNERING_LEVELS = {  # speedcalculation.CORNERING: accepted lateral acceleration, braking
    'cautious': "Cautious (0.30 g in corners)", 'average': "Average (0.45 g)", 'confident': "Confident (0.60 g)", 'racer': "Racer (0.80 g)"}

CORNERING_HINTS = {  # Hairpin speeds: sqrt(a_lat * g * 10 m); lean angle: arctan(a_lat / g); wet: min(0.75 * a_lat, 0.6 g)
    'cautious': "Brakes early and gently, upright in corners (17° lean): rides a tight hairpin (10 m radius) at ~20 km/h. On wet roads (rain in forecast): 0.23 g.",
    'average': "Brakes early, moderate lean (24°): rides a tight hairpin (10 m radius) at ~24 km/h. On wet roads (rain in forecast): 0.34 g.",
    'confident': "Brakes late, leans well (31°, inside pedal up): rides a tight hairpin (10 m radius) at ~28 km/h. On wet roads (rain in forecast): 0.45 g.",
    'racer': "Brakes hard and late, leans close to grip limit (39°): rides a tight hairpin (10 m radius) at ~32 km/h. On wet roads (rain in forecast): 0.60 g (wet grip limit).",
}

DEFAULTS = dict(power=config.DEFAULT_POWER, cda=config.DEFAULT_CDA, weight=config.DEFAULT_WEIGHT, crr=config.DEFAULT_CRR)  # config.toml
# Bike presets, not shown yet (the chips are hidden). Gravel values are placeholders to be confirmed.
RIDER_PRESETS = {
    'Road': dict(cda=DEFAULTS['cda'], crr=DEFAULTS['crr']),
    'Triathlon/TT': dict(cda=(0.23, 0.23, 0.23), crr=0.0035),
    'Gravel': dict(cda=(0.40, 0.42, 0.32), crr=0.0055),
}

ABOUT = """
AerOracle combines elevation data, weather data, and aerodynamic calculations to model the riding time and
weather conditions along a cycling route.

### How to use

1. **Load your route:** upload a TCX, GPX or FIT file, or enter a RideWithGPS link
2. **Set the rider parameters:** power (in the flat, uphill, downhill), weight, drag area (CdA), rolling resistance (Crr or Prr) and cornering style
3. **Choose the options:** automatic climb detection, the weather forecast for a start date and time, and the terrain shadow
4. **Nerd mode, baby!** Adjust every possible variable behind the model - if you are that kind of person.
5. **Click "Analyze route"**

Your settings can be kept as a link: "Save/share settings" below the button creates one with the parts you choose. Opening the
link fills them in again; nothing is stored in your browser or on the server.

### Scientific Basis
Martin, J. C., Milliken, D. L., Cobb, J. E., McFadden, K. L., & Coggan, A. R. (1998). Validation of a Mathematical Model for Road Cycling Power. Journal of Applied Biomechanics, 14(3), 276-291. [https://doi.org/10.1123/jab.14.3.276](https://doi.org/10.1123/jab.14.3.276)

Allen, H., Coggan, A. R., & McGregor, S. (2019). Training and racing with a power meter (3rd ed.). VeloPress.
"""
SOURCE_CODE = f"""
### Source Code
AerOracle is free software under the GNU Affero General Public License (AGPL-3.0). The source code is available at
[{config.SOURCE_URL}]({config.SOURCE_URL}).
""" if config.SOURCE_URL else ""

DATA_SOURCES = """
- **Weather**
    - [Weather data by Open-Meteo.com](https://open-meteo.com/), [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)
    - [Weather data provided by Visual Crossing](https://www.visualcrossing.com/)
    - [meteoblue](https://www.meteoblue.com/)
- **Elevation**
    - [swissALTI3D](https://www.swisstopo.admin.ch/en/height-model-swissalti3d) and [swissBOUNDARIES3D](https://www.swisstopo.admin.ch/en/landscape-model-swissboundaries3d): Federal Office of Topography swisstopo
    - [LiDAR DTMs by Sonny](https://sonny.4lima.de/), [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)
    - [Copernicus DEM](https://dataspace.copernicus.eu/explore-data/data-collections/copernicus-contributing-missions/collections-description/COP-DEM):
      produced using Copernicus WorldDEM-30 © DLR e.V. 2010-2014 and © Airbus Defence and Space GmbH 2014-2018
      provided under COPERNICUS by the European Union and ESA; all rights reserved
    - [ALOS World 3D - 30 m (AW3D30)](https://www.eorc.jaxa.jp/ALOS/en/dataset/aw3d30/aw3d30_e.htm) © JAXA
    - [EU-DEM](https://land.copernicus.eu/imagery-in-situ/eu-dem): produced using Copernicus data and information funded by the European Union - EU-DEM layers
    - [ASTER GDEM V003](https://doi.org/10.5067/ASTER/ASTGTM.003): NASA/METI/AIST/Japan Spacesystems and U.S./Japan ASTER Science Team
    - [SRTM](https://www.earthdata.nasa.gov/data/instruments/srtm): NASA Shuttle Radar Topography Mission
- **Gravity**
    - [World Gravity Map WGM2012](https://doi.org/10.18168/bgi.23): Bonvalot, S. et al. (2012), BGI, CGMW, CNES, IRD
- **Maps, tunnels and bridges**
    - © [OpenStreetMap contributors](https://www.openstreetmap.org/copyright), data under the Open Database License (ODbL)
- **Example route**
    - Tour de France 2022, stage 12, from [RideWithGPS](https://ridewithgps.com/), weather of 14 July 2022 from the Open-Meteo archive
"""


def svg_data_uri(svg):
    return 'data:image/svg+xml;utf8,' + quote(svg)


LOGO = svg_data_uri(
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="-4.5 -1.75 37.5 37.5"><g fill="none" stroke="#fff" stroke-linecap="round">'
    '<circle cx="17" cy="17" r="14" stroke-width="2.5"/><path d="M0 12h12M-2 17h14M0 22h12" stroke-width="2.2" opacity=".7"/></g>'
    '<circle cx="17" cy="17" r="2.5" fill="#fff"/></svg>')


def example_profile_svg():
    """Gradient-colored elevation profile of the example route for the start page."""
    try:
        points = json.loads(EXAMPLE_ROUTE.read_text())['route']['track_points']
    except (OSError, KeyError, ValueError):
        return None
    km = np.array([p['d'] for p in points]) / 1000
    elevation = np.convolve([p['e'] for p in points], np.ones(15) / 15, mode='same')
    floor, top = elevation.min() - 150, elevation.max() + 100
    x = lambda k: 10 + k / km[-1] * 500
    y = lambda e: 240 - (e - floor) / (top - floor) * 220
    edges = np.linspace(0, len(km) - 1, 300).round().astype(int)
    shapes = []
    for a, b in zip(edges[:-1], edges[1:]):
        gradient = (elevation[b] - elevation[a]) / max((km[b] - km[a]) * 1000, 1) * 100
        color = plot_interactive.gradient_color(gradient)
        shapes.append(f'<path d="M{x(km[a]):.1f},240 L{x(km[a]):.1f},{y(elevation[a]):.1f} L{x(km[b]):.1f},{y(elevation[b]):.1f} '
                      f'L{x(km[b]):.1f},240 Z" fill="{color}" stroke="{color}" stroke-width=".5"/>')
    line = ' '.join(f'{x(km[i]):.1f},{y(elevation[i]):.1f}' for i in edges)
    return svg_data_uri(f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 520 250">{"".join(shapes)}'
                        f'<polyline points="{line}" fill="none" stroke="#4a5866" stroke-width="1.5"/></svg>')


EXAMPLE_PROFILE = example_profile_svg()


# --- Housekeeping of the processed files ---

def cleanup_work_dir():
    """Delete analysis folders older than WORK_RETENTION_S."""
    if not WORK_DIR.exists():
        return
    for folder in WORK_DIR.iterdir():
        try:
            if time.time() - folder.stat().st_mtime > WORK_RETENTION_S:
                shutil.rmtree(folder, ignore_errors=True)
        except FileNotFoundError:
            pass


def cleanup_loop():
    while True:
        cleanup_work_dir()
        time.sleep(300)


threading.Thread(target=cleanup_loop, daemon=True, name='aeroracle-cleanup').start()


# --- Progress of running analyses ---

class ProgressLog:
    """
    Steps of the running analyses, taken from the model's console output ("- Replacing Elevation Data", ...).
    Output is attributed to an analysis by the thread running it, so concurrent analyses do not mix.
    """
    def __init__(self):
        self._jobs = {}
        self._lock = threading.Lock()
        self._local = threading.local()

    def start(self, job_id):
        with self._lock:
            self._jobs[job_id] = dict(started=time.time(), steps=[])
        self._local.job = job_id

    def finish(self):
        job_id = getattr(self._local, 'job', None)
        self._local.job = None
        with self._lock:
            self._jobs.pop(job_id, None)

    def active(self):
        """True while the current thread runs an analysis."""
        return getattr(self._local, 'job', None) is not None

    def add(self, text):
        """Add the step(s) printed by the current thread's analysis; level 1 for indented (tab) lines."""
        job_id = getattr(self._local, 'job', None)
        if job_id is None:
            return
        for line in text.splitlines():
            message = line.strip().lstrip('-').strip()
            if message and not message.startswith('└'):  # Resource monitoring details
                with self._lock:
                    if job_id in self._jobs:
                        self._jobs[job_id]['steps'].append((1 if line.startswith('\t') else 0, message))

    def status(self, job_id):
        """(seconds since the start, [(level, message), ...]) or None if the analysis is not running."""
        with self._lock:
            job = self._jobs.get(job_id)
            return (time.time() - job['started'], list(job['steps'])) if job else None


class ProgressStdout:
    """
    Console output: during an analysis only to its progress log, so route details never reach the server log (journald)
    """
    def __init__(self, stream, progress):
        self._stream, self._progress = stream, progress

    def write(self, text):
        if self._progress.active():
            self._progress.add(text)
            return len(text)
        return self._stream.write(text)

    def __getattr__(self, name):
        return getattr(self._stream, name)


PROGRESS = ProgressLog()
sys.stdout = ProgressStdout(sys.stdout, PROGRESS)


def progress_panel(elapsed=0, steps=()):
    steps = list(steps) or [(0, "Starting the analysis")]
    return html.Div([
        html.Div([html.Span(className='ao-spinner'), html.B("Analyzing your route"), html.Span(f"{elapsed:.0f} s", className='ao-hint')],
                 className='ao-progress-head'),
        html.Ol([html.Li(message, className=('current' if i == len(steps) - 1 else 'done') + (' sub' if level else ''))
                 for i, (level, message) in enumerate(steps)]),
    ], className='ao-card ao-card-body')


# --- Analysis ---

class AnalysisError(Exception):
    """Error with a message for the user."""


def save_route(key, upload_contents, upload_filename, url, example=False):
    """
    Write the route to the analysis folder: the uploaded file, the downloaded RideWithGPS JSON or a copy of the example.
    Returns (path, file name stem for the downloads).
    """
    folder = WORK_DIR / key
    folder.mkdir(parents=True)
    if example:
        path = folder / 'input.json'
        shutil.copy(EXAMPLE_ROUTE, path)
        return path, EXAMPLE_ROUTE.stem

    if upload_contents:
        extension = Path(upload_filename).suffix.lower()
        if extension not in ('.tcx', '.gpx', '.fit'):
            raise AnalysisError('Please upload a TCX, GPX or FIT file.')
        data = base64.b64decode(upload_contents.split(',', 1)[1])
        if len(data) > MAX_UPLOAD_BYTES:
            raise AnalysisError('Maximum file size: 10 MB')
        path = folder / f'input{extension}'
        path.write_bytes(data)
        return path, Path(upload_filename).stem

    match = RWGPS_URL.search(url or '')
    if not match:
        raise AnalysisError('Could not extract route/trip ID from the link. Please use the format https://ridewithgps.com/routes/12345678 '
                            '(optionally with ?privacy_code=XYZ for private routes/trips)')
    route_type, route_id = match.groups()
    path = folder / 'input.json'
    try:
        utilities.rwgps_download(SimpleNamespace(url=url, input=str(path)))
    except SystemExit:
        raise AnalysisError(f'Failed to download {route_type[:-1]} from RideWithGPS. Please check the link and the privacy code '
                            f'in the link in case of a private {route_type[:-1]}.')
    except requests.exceptions.RequestException as e:
        raise AnalysisError(f'Network error while downloading from RideWithGPS: {e}')
    return path, f'ridewithgps_{route_type}_{route_id}'


def analyze(route_path, settings):
    """Run the model; returns (args, data)."""
    argv = [
        '--input', str(route_path),
        '--power', str(settings['power_flat']), str(settings['power_up']), str(settings['power_down']),
        '--weight', str(settings['weight']),
        '--cda', str(settings['cda_flat']), str(settings['cda_up']), str(settings['cda_down']),
        '--crr', str(settings['crr']),
        '--cornering', settings['cornering'],
        '--quiet',
    ]
    if settings['climbs']:
        argv.append('--climbs')
    args = parameters.Parameters(argv)
    args.time = settings['start_time'] or False  # datetime, bypassing the date parsing of the command line
    args.terrain_shadow = settings.get('terrain_shadow', False)  # Opt-in in the web app (the command line always calculates it)
    args.output = False
    args.weather_file = settings.get('weather_file')  # Stored weather instead of API calls (example route)
    for key, value in settings.get('model', {}).items():  # Nerd mode values
        setattr(args, key, value)

    data = assets.Assets(args)
    utilities.set_start_time(args, data)
    data = speedcalculation.__init__(args, data)
    if args.climbs:
        utilities.climb_detection(data)
    data = utilities.correct_peak_location(args, data)
    return args, data


def write_outputs(key, data, course_name):
    """
    Write TCX to the analysis folder, with the FIT course point types for converting it on download
    (GPX and FIT: see converted_file).
    """
    folder = WORK_DIR / key
    tcx_path = folder / 'route.tcx'
    tcx_writer.write_tcx(str(tcx_path), data.track)
    if course_name:
        tcx_writer.update_tcx_name(tcx_path, course_name)
    (folder / FIT_POINT_TYPES_FILE).write_text(json.dumps(tcx_writer.fit_point_types(data.track)))


CSV_COLUMNS = {'distance_m': 'distance_m', 'lat': 'lat', 'lon': 'lon', 'elevation_m': 'elevation_m', 'gradient': 'gradient',
               'speed_ms': 'speed_ms', 'rider_power_w': 'power_w', 'headwind_ms': 'headwind_ms', 'yaw_angle_deg': 'yaw_deg',
               'air_density_kgm3': 'air_density_kgm3', 'temperature_c': 'temperature_c'}


def write_csv(key, args, data):
    """Per-point model data as CSV in the analysis folder."""
    track = data.track
    columns = {name: track[column] for column, name in CSV_COLUMNS.items() if track.has(column)}
    columns['cda_m2'] = speedcalculation.effective_cda(args, track['gradient'])
    columns['time_s'] = track['timestamp'] - track['timestamp'][0]
    pl.DataFrame(columns).write_csv(WORK_DIR / key / 'route.csv', float_precision=6)


FIT_POINT_TYPES_FILE = 'fit_point_types.json'
GPSBABEL_AVAILABLE = shutil.which('gpsbabel') is not None


def download_name(file_stem, course_name=None):
    """File name (without suffix) of the downloads: the course name if the user renamed the course, else <route>_processed."""
    if course_name:
        name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', '', course_name).strip().strip('.')
        name = re.sub(r'\s+', '_', name)  # Spaces as underscores, like the names of uploaded files
        if name:
            return name[:120]
    return f'{file_stem}_processed'


def converted_file(folder, suffix):
    """
    GPX or FIT of the analysis folder, converted from TCX with gpsbabel on the first download. None if the conversion fails.
    """
    path = folder / f'route{suffix}'
    if path.exists():
        return path
    partial = folder / f'route.partial{suffix}'  # Renamed when complete: a second click never gets a half-written file
    if suffix == '.fit':
        types_file = folder / FIT_POINT_TYPES_FILE
        types = json.loads(types_file.read_text()) if types_file.exists() else []
        done = tcx_writer.write_fit(folder / 'route.tcx', partial, point_types=types)
    else:
        done = tcx_writer.convert(folder / 'route.tcx', partial)
    if not done or not partial.exists():
        partial.unlink(missing_ok=True)
        return None
    partial.replace(path)
    return path


def log_analysis(data, success):
    try:
        import tracker
        if success:
            height_diff = np.diff(data.track['elevation_m'])
            tracker.log_analysis(distance_km=data.track['distance_m'][-1] / 1000,
                                 elevation_gain_m=int(np.sum(height_diff[height_diff > 0])), success=True)
        else:
            tracker.log_analysis(distance_km=None, elevation_gain_m=None, success=False)
    except Exception:
        pass  # Don't fail the app if tracking fails


def summit_markers(track, climbs):
    """The summits of all detected climbs (as in the climbs table), or the highest point without climbs; with their track point index."""
    distance_km = track['distance_m'] / 1000
    summits = climbs
    if not summits:
        top = int(np.nanargmax(track['elevation_m']))
        summits = [dict(top_km=float(distance_km[top]), top_m=float(track['elevation_m'][top]))]
    return [dict(s, index=int(np.argmin(np.abs(distance_km - s['top_km'])))) for s in summits]


# --- Result layout ---

def format_duration(seconds):
    seconds = int(seconds)
    return f"{seconds // 3600}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


def format_time_change(seconds):
    """Signed time difference, e.g. '+3:12 min', '−0:42 min', '+1:03:12 h', '±0:00 min'."""
    rounded = int(round(seconds))
    sign = '+' if rounded > 0 else '−' if rounded < 0 else '±'
    rounded = abs(rounded)
    if rounded >= 3600:
        return f"{sign}{rounded // 3600}:{rounded % 3600 // 60:02d}:{rounded % 60:02d} h"
    return f"{sign}{rounded // 60}:{rounded % 60:02d} min"


WIND_HELP = ("Mean wind along your direction of travel, time-weighted. The time is how much longer (+) or shorter (−) your ride "
             "is than without wind. Headwind costs more time than the same tailwind saves, so even wind at an average of ±0 m/s can "
             "cost time.")


def power_legend(names):
    """Colors of the power decomposition, in the head of the lower plot like the gradient scale."""
    return html.Div([*(html.Span([html.I(style={'background': plot_interactive.POWER_SINK_COLORS[name]}), name]) for name in names),
                     html.Span([html.I(className='ao-legend-line'), "Elevation"])], className='ao-powerlegend')


def gradient_scale_legend():
    """Gradient bands as one bar, labeled at the boundaries like a ruler."""
    colors, boundaries = plot_interactive.gradient_scale()
    return html.Div([
        html.Span("Gradient", className='ao-gradscale-unit ao-gradscale-name'),
        html.Div([
            html.Div([html.I(style={'background': color}) for color in colors], className='ao-gradscale-bar'),
            html.Div([html.Span(f"{limit:g}".replace('-', '−'), style={'left': f'{100 * (k + 1) / len(colors):.3f}%'})
                      for k, limit in enumerate(boundaries)], className='ao-gradscale-ticks'),
        ], className='ao-gradscale-ruler'),
        html.Span("%", className='ao-gradscale-unit'),
    ], className='ao-gradscale', title="Gradient [%] of the profile's color bands")


def card(title, children, hint=None, head_extra=None, body_class='ao-card-body'):
    head: list = [html.H2(title)]
    if hint or head_extra:
        head.append(html.Div([html.Span(hint, className='ao-hint') if hint else None, head_extra],
                             style={'display': 'flex', 'gap': '12px', 'alignItems': 'center', 'flexWrap': 'wrap'}))
    return html.Section([html.Div(head, className='ao-card-head'), html.Div(children, className=body_class)], className='ao-card')


WEIGHTED_POWER_INFO = ("Power you could have held at a perfectly steady pace for the same effort "
                       "(Allen, H., Coggan, A. R., & McGregor, S. (2019). Training and racing with a power meter (3rd ed.). VeloPress.)")


def help_label(text, help_text, help_id, href=None):
    """Dotted-underlined text with a tooltip on hover or tap; a link where href is given."""
    if href:
        mark = html.A(text, id=help_id, href=href, target='_blank', rel='noopener', className='ao-has-help')
    else:
        mark = html.Span(text, id=help_id, tabIndex=0, className='ao-has-help')
    return html.Span([mark, dbc.Tooltip(help_text, target=help_id, placement='top', trigger='hover legacy')])  # Hover on PCs, tap on phones


def computer_field(label, value, unit, sub=None, info=None):
    if info:
        label = help_label(label, info, 'help-' + re.sub(r'\W+', '-', label.lower()))
    return html.Div([html.Span(label, className='ao-label'), html.Span([value, html.Small(unit)], className='ao-big'),
                     *([html.Span(sub, className='ao-sub')] if sub else [])], className='ao-cfield')


WHATIF_LABEL_SPACE = '72px'  # Kept free on both sides of the bars for their labels


def whatif_chart(sensitivities, pct):
    """Horizontal bars per parameter: −pct (pale) and +pct (solid), green = faster, red = slower."""
    rows = sorted(sensitivities, key=lambda s: -abs(s.plus_s))
    limit = max(60, max(max(abs(s.minus_s), abs(s.plus_s)) for s in rows) * 1.3)  # Longest bar: 1/1.3 of the half width
    # Position on the track: the center line ± half of the chart width minus the label space
    position = lambda fraction: f'calc(50% + (50% - {WHATIF_LABEL_SPACE}) * {fraction:.4f})'

    def bar(seconds, kind):
        fraction = abs(seconds) / limit
        faster = seconds < 0  # Faster grows to the left of the center line, its label beyond the bar's outer end
        side = 'right' if faster else 'left'
        return [html.Div(className=f"ao-bar {kind} {'faster' if faster else 'slower'}",
                         style={side: '50%', 'width': f'calc((50% - {WHATIF_LABEL_SPACE}) * {fraction:.4f})'}),
                html.Div(utilities.format_time_change(seconds), className='ao-bar-label',
                         style={side: f'calc({position(fraction)} + 6px)', 'top': '2px' if kind == 'minus' else '22px'})]

    return html.Div([
        html.Div([html.Div(), html.Div([html.Span("← faster", className='faster'), html.Span("slower →", className='slower')],
                                       className='ao-whatif-direction')], className='ao-whatif-axis'),
        *[html.Div([html.Div([html.B(s.parameter), html.Span(f"±{pct:g}% = ±{s.step}")], className='ao-whatif-name'),
                    html.Div(bar(s.minus_s, 'minus') + bar(s.plus_s, 'plus'), className='ao-whatif-bars')], className='ao-whatif-row')
          for s in rows],
        html.Div([html.Span([html.I(style={'opacity': .5}), f"{pct:g}% lower"]), html.Span([html.I(), f"{pct:g}% higher"]),
                  html.Span("Power and CdA change on flats, climbs and descents alike")], className='ao-whatif-key'),
    ], className='ao-whatif')


def climbs_table(args, climbs):
    if not args.climbs:
        return html.P("Climb detection is off (step 3).", className='ao-hint')
    if not climbs:
        return html.P("No climbs of at least 500 m length and 50 m height found.", className='ao-hint')
    return html.Div(html.Table([
        html.Thead(html.Tr([html.Th("Top"), html.Th("Start at km"), html.Th("Top at km"), html.Th("Length"), html.Th("Average")])),
        html.Tbody([html.Tr([
            html.Td(f"{c['top_m']:.0f} m"), html.Td(f"{c['start_km']:.1f}"), html.Td(f"{c['top_km']:.1f}"), html.Td(f"{c['length_km']:.1f} km"),
            html.Td([f"{c['grade_pct']:.1f}%", html.Span(className='ao-gbar', style={
                'width': f"{max(4, round(c['grade_pct'] * 5))}px", 'background': plot_interactive.gradient_color(c['grade_pct'])})]),
        ], className='ao-climb-row', title="Show this climb in the profile and on the map",
           **{'data-start': f"{c['start_km']:.3f}", 'data-end': f"{c['top_km']:.3f}"}) for c in climbs]),  # Used by hover_sync.js
    ], className='ao-climbs'), className='ao-tablewrap')


def uv_info(uv_index):
    """Protection advice for a UV index (Swiss Federal Office of Public Health, BAG)."""
    if uv_index < 3:
        return "Low: no protection required."
    elif uv_index < 6:
        return "Moderate: stay in shade near midday. Protection required: wear shirt, sunglasses and sunscreen."
    elif uv_index < 8:
        return "High: reduce sun exposure between 10:00 and 16:00. Protection required: wear shirt, sunglasses and sunscreen."
    elif uv_index < 11:
        return "Very high: minimize sun exposure between 10:00 and 16:00. Additional protection required: seek shade and wear shirt, sunglasses and sunscreen."
    return "Extreme: avoid sun exposure between 10:00 and 16:00. Additional protection required: seek shade and wear shirt, sunglasses and sunscreen."


def temperature_range(temperature):
    """Lowest to highest temperature, one value if they round alike."""
    low, high = (int(round(float(f(temperature)))) for f in (np.nanmin, np.nanmax))
    text = lambda t: f"{t}".replace('-', '−')
    return f"{text(low)} °C" if low == high else f"{text(low)} to {text(high)} °C"


def conditions(args, data):
    track, weather = data.track, data.weather_summary
    wind = utilities.time_weighted_mean(track, track['headwind_ms'])
    yaw = np.round(utilities.time_weighted_mean(track, track['yaw_angle_deg']) * 10) / 10
    warning = utilities.daylight_warning(args, data)
    temperature = track['temperature_c']
    items = [
        ("Temperature", temperature_range(temperature), "along the route"),
        ("Inline wind", [f"{abs(wind):.1f} m/s", html.Span(f" · {format_time_change(speedcalculation.wind_time_effect_s(args, track))}",
                                                           className='ao-wx-extra')],
         f"{'head' if wind >= 0 else 'tail'} wind, time-weighted"),
        ("Mean yaw", f"{yaw:+.1f}°", "wind from the right" if yaw > 0 else "wind from the left" if yaw < 0 else "head-on"),
    ]
    if weather.sunshine_fraction is not None:
        items.append(("Sunshine", f"{weather.sunshine_fraction * 100:.0f}%", "of riding time"))
    sun = shade.summary(track)
    if sun:  # Mountains, tunnels and the Earth itself (night); clouds are in "Sunshine"
        shaded = [sun[shade.STATE_NAMES[k]] for k in (shade.SHADE, shade.TUNNEL, shade.NIGHT)]
        shade_km, shade_s = sum(km for km, _ in shaded), sum(s for _, s in shaded)
        items.append(("Terrain shadow", f"{shade_km:.0f} km", f"{shade_km / (track['distance_m'][-1] / 1000) * 100:.0f}% of the distance, "
                                                               f"{format_duration(shade_s)} h"))
    if weather.precipitation_mm is not None:
        items.append(("Precipitation", f"{weather.precipitation_mm:.1f} mm", "during the ride"))
    if warning:  # Only when part of the ride is in the dark
        items.append(("Daylight", "Bring lights", warning))
    uv = weather.uv_index_max
    help_texts = {"Inline wind": WIND_HELP}
    if uv is not None:  # Only in forecasts, not for past dates
        help_texts["UV index"] = f"UV index {uv:.1f}. {uv_info(uv)} Source: Swiss Federal Office of Public Health (BAG), www.bag.admin.ch/uv-index"
        items.append(("UV index", f"{uv:.1f}", uv_info(uv).split(':')[0]))
    return html.Div([html.Div([html.Span(help_label(label, help_texts[label], 'help-' + re.sub(r'\W+', '-', label.lower()))
                                         if label in help_texts else label, className='ao-label'), html.B(value), html.Small(sub)])
                     for label, value, sub in items], className='ao-wx')


def echelon_table(data):
    """Stretches with strong cross wind, rows clickable as in the climbs table."""
    if not hasattr(data, 'echelons'):
        return html.Div("Needs the weather forecast.", className='ao-hint')
    if not data.echelons:
        return html.Div("No stretch with strong cross wind.", className='ao-hint')
    return html.Div(html.Table([
        html.Thead(html.Tr([html.Th(h) for h in ("Start at km", "End at km", "Length", "Cross wind", "From", "Yaw")])),
        html.Tbody([html.Tr([
            html.Td(f"{e['start_km']:.1f}"), html.Td(f"{e['end_km']:.1f}"), html.Td(f"{e['end_km'] - e['start_km']:.1f} km"),
            html.Td(f"{e['crosswind_ms']:.1f} m/s"), html.Td(e['side']), html.Td(f"{e['yaw_deg']:.0f}°"),
        ], className='ao-climb-row', title="Show this stretch in the profile and on the map",
           **{'data-start': f"{e['start_km']:.3f}", 'data-end': f"{e['end_km']:.3f}"}) for e in data.echelons]),  # Used by hover_sync.js
    ], className='ao-climbs'), className='ao-tablewrap')


def nerd_card(args, data):
    """Numbers for nerds: sections, where the time goes, ride figures, echelons, CSV."""
    track = data.track
    dt = np.append(np.diff(track['timestamp']), 0)
    step = np.append(np.diff(track['distance_m']), 0)
    power, gradient, limit = track['rider_power_w'], track['gradient'], args.gradient_threshold
    total_s = dt.sum()
    rows = []
    for name, mask in (('Flat', (gradient > -limit) & (gradient < limit)), ('Uphill', gradient >= limit), ('Downhill', gradient <= -limit)):
        seconds, km = dt[mask].sum(), step[mask].sum() / 1000
        if seconds:
            rows.append(html.Tr([html.Td(name), html.Td(f"{km:.1f} km"), html.Td(format_duration(seconds)), html.Td(f"{seconds / total_s:.0%}"),
                                 html.Td(f"{km / seconds * 3600:.1f} km/h"), html.Td(f"{np.sum(power[mask] * dt[mask]) / seconds:.0f} W"),
                                 html.Td(f"{np.sum(power[mask] * dt[mask]) / 1000:.0f} kJ")]))
    sections = html.Div(html.Table([html.Thead(html.Tr([html.Th(h) for h in ("Section", "Distance", "Time", "Share", "Speed", "Power", "Work")])),
                                    html.Tbody(rows)], className='ao-climbs'), className='ao-tablewrap')

    effects = speedcalculation.time_effects(args, track)
    labels = {'Wind': "vs. still air", 'Air density': "vs. 15 °C standard atmosphere",
              'Wet roads': "vs. dry roads", 'Drafting': "vs. riding alone", 'Sprints': "vs. no sprints"}
    longest = max([abs(v) for v in effects.values()] + [1])
    time_rows = [html.Div([html.Span([name, html.Small(labels[name])]),
                           html.Span(html.Span(className='ao-nerd-bar ' + ('minus' if value < 0 else 'plus'),
                                               style={'width': f"{abs(value) / longest * 100:.1f}%"})),
                           html.Span(utilities.format_time_change(value), className='ao-nerd-val')], className='ao-nerd-time')
                 for name, value in effects.items()]

    figures = [("Variability index", f"{args.power_weighted_w / max(args.power_avg_w, 1):.2f}", "weighted / average")]
    if track.has('air_density_kgm3'):
        figures.append(("Air density", f"{np.average(track['air_density_kgm3'], weights=dt):.3f}", "kg/m³, mean"))
    if track.has('yaw_angle_deg'):
        yaw = np.abs(track['yaw_angle_deg'])
        figures.append(("Yaw angle", f"{np.average(yaw, weights=dt):.1f}°", f"mean, 90 % below {np.percentile(yaw, 90):.1f}°"))

    def figure_grid(items):
        return html.Div([html.Div([html.Span(label, className='ao-label'), html.B(value), html.Small(sub)]) for label, value, sub in items],
                        className='ao-wx')

    parts = [html.H3("By section", className='ao-nerd-sub'), sections,
             *([html.H3("Where the time goes", className='ao-nerd-sub'), html.Div(time_rows, className='ao-nerd-times')] if time_rows else []),
             html.H3("Ride figures", className='ao-nerd-sub'), figure_grid(figures)]
    if args.group_size > 1:
        parts += [html.H3("Possible echelons", className='ao-nerd-sub'), echelon_table(data)]
    parts.append(html.Div([html.Button([html.B("CSV"), html.Span("per point")], id='download-csv-button', className='ao-dl', n_clicks=0),
                           dcc.Download(id='download-csv'), html.Div(id='download-csv-message')], className='ao-nerd-csv'))
    return card("Numbers for nerds", parts)


def dem_sources(track):
    """Names of the DEMs the elevations come from, the one used for most points first."""
    return [str(name) for name, _ in track.points['dem_source'].drop_nulls().value_counts(sort=True).iter_rows()]


# FIT course point types (tcx_writer.FIT_COURSE_POINT_TYPES) of climbs and of turn-by-turn directions
CLIMB_CUE_TYPES = {'summit', 'valley', 'fourth_category', 'third_category', 'second_category', 'first_category', 'hors_category'}
TURN_CUE_TYPES = {'left', 'right', 'straight', 'left_fork', 'right_fork', 'middle_fork', 'slight_left', 'sharp_left',
                  'slight_right', 'sharp_right', 'u_turn'}


PRINT_LOGO = LOGO.replace('%23fff', '%2315202b')  # Dark ink on paper
PRINT_ICON = svg_data_uri(
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="#1d4f91" stroke-width="2" stroke-linejoin="round">'
    '<path d="M6 9V3h12v6M6 18H4v-7h16v7h-2M7 14h10v7H7z"/></svg>')


def request_host():
    """Domain the visitor used, e.g. aeroiseverything.net (empty outside a request)."""
    try:
        return flask.request.host
    except RuntimeError:
        return ""


def print_sheet(title, when, figures, meta, climbs, sources, color):
    """A4 printout, hidden on screen; map and profile images are added in the browser on printing (hover_sync.js)."""
    host = request_host()
    rows = [html.Tr([html.Td(f"Climb #{k}"), html.Td(f"{c['start_km']:.1f}"), html.Td(f"{c['top_km']:.1f}"), html.Td(f"{c['length_km']:.1f} km"),
                     html.Td(f"{c['grade_pct']:.1f}%"), html.Td(f"{c['top_m']:.0f} m")]) for k, c in enumerate(climbs, 1)]
    return html.Div([
        html.Header([html.Div([html.H1(title), *([html.Div(when, className='ao-print-when')] if when else [])]),
                     html.Div([html.Div([html.Img(src=PRINT_LOGO, alt=""), "AerOracle"]), html.Small(host)], className='ao-print-brand')]),
        html.Div([html.Div([html.Div(label, className='ao-print-k'), html.Div([value, html.Small(unit)], className='ao-print-v'),
                            *([html.Div(sub, className='ao-print-s')] if sub else [])]) for label, value, unit, sub in figures],
                 className='ao-print-fields'),
        html.Div([html.Span([html.B(f"{label}: "), value]) for label, value in meta], className='ao-print-meta'),
        html.Img(id='print-map', alt="Route map", className='ao-print-map'),
        html.Img(id='print-profile', alt="Elevation profile", className='ao-print-profile'),
        *([html.Table([html.Thead(html.Tr([html.Th(""), html.Th("Start at km"), html.Th("Top at km"), html.Th("Length"), html.Th("Average"), html.Th("Top")])),
                       html.Tbody(rows)], className='ao-print-climbs')] if climbs else []),
        html.Footer([html.Span(f"Data: {sources}"), html.Span(f"v{utilities.get_version()[0]}")]),
    ], className='ao-print-sheet', **{'data-color': color})


def climbs_detected(count):
    return "No climbs detected" if count == 0 else f"{count} climb{'' if count == 1 else 's'} detected"


# Download buttons: where the file goes on the head unit (copied by USB)
DOWNLOAD_TARGETS = {"TCX": "Garmin: into Garmin/NewFiles folder", "FIT": "Garmin: into Garmin/Courses folder",
                    "GPX": "Wahoo: into routes folder"}


def cue_contents(track):
    """What the cues of the downloadable files contain, e.g. "Contains climbs and turn-by-turn directions as cues" (None without either)."""
    types = [tcx_writer.fit_course_point_type(t) for t in track.cues['type'].to_list()]
    count = lambda names: sum(t in {tcx_writer.FIT_COURSE_POINT_TYPES[n] for n in names} for t in types)
    summits = count(CLIMB_CUE_TYPES - {'valley'})  # One summit (or category) cue per climb
    contents = []
    if count(CLIMB_CUE_TYPES):
        contents.append("a climb" if summits == 1 else "climbs")
    if count(TURN_CUE_TYPES):
        contents.append("turn-by-turn directions")
    return f"Contains {' and '.join(contents)} as cues" if contents else None


def results_layout(key, args, data, settings, theme='light', title="AerOracle"):
    track = data.track
    timestamp, distance_km, elevation = track['timestamp'], track['distance_m'] / 1000, track['elevation_m']
    ride_s = timestamp[-1] - timestamp[0]
    height_diff = np.diff(elevation)
    ascent, descent = float(np.sum(height_diff[height_diff > 0])), float(-np.sum(height_diff[height_diff < 0]))
    has_weather = args.time is not False and track.has('temperature_c')
    climbs = utilities.climb_summary(track) if args.climbs else []
    summits = summit_markers(track, climbs)
    timezone = utilities.route_timezone(track)
    finish = datetime.fromtimestamp(args.time + ride_s, timezone).strftime('%H:%M') if args.time else None

    meta = []
    if args.time:
        meta += [("Start", datetime.fromtimestamp(args.time, timezone).strftime('%a %-d %b %Y, %H:%M')),
                 ("Weather provider", f"{utilities.WEATHER_PROVIDER_NAMES[args.weather]}{' (stored)' if settings.get('weather_file') else ''}")]
    dems = dem_sources(track)
    meta += [("DEMs" if len(dems) > 1 else "DEM", ', '.join(dems) or "none"),
             ("Power", f"{args.power.flat:.0f} / {args.power.uphill:.0f} / {args.power.downhill:.0f} W")]

    fields = html.Section([
        computer_field("Riding time", format_duration(ride_s), "h", f"Finishing time {finish}" if finish else None),
        computer_field("Total distance", f"{distance_km[-1]:.2f}", "km", climbs_detected(len(climbs)) if args.climbs else None),
        computer_field("Average speed", f"{distance_km[-1] / ride_s * 3600:.2f}", "km/h"),
        computer_field("Ascent", f"+{ascent:.0f}", "m"),  # Highest point and finish elevation: see the profile
        computer_field("Descent", f"−{descent:.0f}", "m"),
        computer_field("Weighted power", f"{args.power_weighted_w:.0f}", "W",
                       f"average {args.power_avg_w:.0f} W · {args.power_avg_w * ride_s / 1000:.0f} kcal", info=WEIGHTED_POWER_INFO),
    ], className='ao-fieldsbar', **{'aria-label': 'Key figures'})

    pills = []
    if getattr(data, 'tunnel_distance', 0):
        pills.append(html.Span([html.B(f"{data.tunnel_distance:.2f} km"), " tunnels & underpasses"], className='ao-pill'))
    # Weather is shown in the profile (temperature) and the conditions card only

    options = plot_interactive.color_options(args, data)
    selected = next(name for name in ('Terrain shadow', 'Wind', 'Speed') if name in options)  # Terrain shadow if it was calculated
    sources = ', '.join(['© OpenStreetMap contributors', *([utilities.WEATHER_PROVIDER_NAMES[args.weather]] if has_weather else []), *args.dem])
    power_grid = speedcalculation.rider_power_grid(args, data.track)
    route_card = html.Section([
        html.Div([html.H2("Route"), html.Div([html.Label("Color by", htmlFor='map-color', className='ao-hint'),
                                              dbc.Select(id='map-color', options=list(options), value=selected, size='sm')],
                                             className='ao-colorby')], className='ao-card-head'),
        dcc.Graph(id='route-map', figure=plot_interactive.map_figure(args, data, options, selected, summits, theme=theme),
                  config={'scrollZoom': True, 'displaylogo': False}),
        html.Div([
            html.Div([segmented('profile-view', [{'label': "Elevation and temperature" if has_weather else "Elevation", 'value': 'elevation'},
                                                 {'label': "Power decomposition", 'value': 'power'}], 'elevation'),
                      html.Div([html.Div(gradient_scale_legend(), id='gradient-legend', className='ao-legend-slot'),
                                html.Div(power_legend([*power_grid['sinks'], 'Drivetrain']), id='power-legend',
                                         className='ao-legend-slot ao-invisible')],
                               className='ao-legend-stack')],  # Both legends take the same space: the plot does not move on switching
                     style={'display': 'flex', 'justifyContent': 'space-between', 'gap': '12px', 'flexWrap': 'wrap', 'alignItems': 'center'}),
            html.Div(dcc.Graph(id='route-profile', figure=plot_interactive.profile_figure(args, data, summits, theme=theme),
                               config={'displaylogo': False}), id='elevation-view'),
            html.Div([dcc.Graph(id='route-power', figure=plot_interactive.rider_power_figure(args, data, power_grid, summits, theme=theme),
                                config={'displaylogo': False}),
                      html.Div("Where your power goes: the power you pedal, split by what it overcomes. Downhill stretches without "
                               "pedalling stay empty.", className='ao-hint')],
                     id='power-view', hidden=True),
            html.Div(f"Select a stretch to zoom in, double click to zoom out. Data: {sources}", className='ao-hint'),
        ], className='ao-card-body', style={'borderTop': '1px solid var(--ao-line)'}),
        dcc.Store(id='map-color-options', data=options),
    ], className='ao-card')

    folder = WORK_DIR / key
    def download_button(fmt):
        if fmt == "TCX":  # Written with the analysis; GPX and FIT are converted from it on the first click
            available = (folder / 'route.tcx').exists()
        else:
            available = GPSBABEL_AVAILABLE
        text = DOWNLOAD_TARGETS[fmt] if available or fmt == "TCX" else "needs gpsbabel 1.10 or newer"
        return html.Button([html.B(fmt), html.Span(text)], id=f'download-{fmt.lower()}-button', className='ao-dl',
                           disabled=not available, n_clicks=0)

    when = (f"{datetime.fromtimestamp(args.time, timezone).strftime('%a %-d %b %Y, %H:%M')} → {finish}" if args.time else None)
    figures = [("Riding time", format_duration(ride_s), "h", f"finish {finish}" if finish else None),
               ("Distance", f"{distance_km[-1]:.1f}", "km", climbs_detected(len(climbs)) if args.climbs else None),
               ("Average speed", f"{distance_km[-1] / ride_s * 3600:.1f}", "km/h", None),
               ("Ascent", f"+{ascent:.0f}", "m", None),
               ("Descent", f"−{descent:.0f}", "m", None),
               ("Weighted power", f"{args.power_weighted_w:.0f}", "W", f"average {args.power_avg_w:.0f} W")]
    print_meta = [item for item in meta if item[0] != "Start"] + (
        [("Nerd settings", '; '.join(f"{label}: {value}" for label, value in settings['nerd_changed']))] if settings.get('nerd_changed') else [])

    return html.Div([
        html.Div([*[html.Span([html.Span(f"{label}: ", className='ao-meta-label'), value]) for label, value in meta],
                  html.Button([html.Img(src=PRINT_ICON, alt=""), "Print / PDF"], id='print-button', className='ao-print-button', n_clicks=0)],
                 className='ao-ride-meta'),
        print_sheet(title, when, figures, print_meta, climbs, sources, 'Wind' if 'Wind' in options else 'Speed'),
        *([html.Div([html.B("Nerd settings"), html.Span('; '.join(f"{label}: {value}" for label, value in settings['nerd_changed']))],
                    className='ao-nerd-flag')] if settings.get('nerd_changed') else []),
        *([dbc.Alert(utilities.daylight_warning(args, data), color='warning', className='mb-0')]
          if args.time and utilities.daylight_warning(args, data) else []),
        fields,
        *([html.Div(pills, className='ao-pills')] if pills else []),
        route_card,
        *([nerd_card(args, data)] if settings.get('nerd') else []),
        html.Div([card(f"What if a value changes by ±{args.whatif_pct:g}%?", whatif_chart(speedcalculation.sensitivities(args, track), args.whatif_pct), hint="Only one parameter changes at a time"),
                  card("Climb" if len(climbs) == 1 else "Climbs", climbs_table(args, climbs), hint=f"{len(climbs)} detected" if args.climbs else None)],
                 className='ao-twocol'),
        *([card("Conditions", conditions(args, data),
                hint=f"One {utilities.WEATHER_PROVIDER_NAMES[args.weather]} forecast per {data.weather_summary.forecast_interval_s // 60} min of riding time"
                     + (" (stored for the example)" if settings.get('weather_file') else ""))]
          if has_weather else []),
        card("Take it to your head unit", [
            html.Div([download_button("TCX"), download_button("FIT"), download_button("GPX")], className='ao-downloads'),
            html.Div(["Connect your head unit by USB and copy the file into the folder shown. Not every device accepts every format: "
                      "if the route doesn't show up, check your device's manual.", html.Br(),
                      "On selected Garmin devices, the Virtual Partner shows whether you're ahead or behind schedule (TCX and FIT only)."],
                     className='ao-hint', style={'marginTop': '10px'}),
            html.Div(id='download-message'),
        ], hint=cue_contents(track)),
    ], className='ao-results')


def start_page():
    return html.Div([
        html.Section([
            html.Div([
                html.Div("Cycling power model · high-resolution terrain · weather forecast", className='ao-label'),
                html.H1("How long will your ride take?"),
                html.P("From your power, weight, CdA and Crr, AerOracle computes your speed along the route, accounting for "
                       "gradient, cornering, momentum and the weather at the time you pass each point."),
                html.Div([dbc.Button("Try a sample route", id='try-sample', color='primary'),
                          html.A("Load your route", href='#setup', className='btn btn-outline-primary ao-only-stacked')], className='ao-cta'),
            ], className='ao-hero-text'),
            html.Div(html.Img(src=EXAMPLE_PROFILE, alt="Elevation profile of the sample route") if EXAMPLE_PROFILE else None, className='ao-hero-art'),
        ], className='ao-hero'),
        html.Div([
            html.Div([html.H3("Wind along the route"), html.P("Forecast up to every 10 minutes of riding time, projected onto your direction of travel.")], className='ao-feature'),
            html.Div([html.H3("High-quality elevation data"), html.P("Worldwide, high-resolution terrain models, corrected for tunnels and bridges.")], className='ao-feature'),
            html.Div([html.H3("Ready for your head unit"), html.P("TCX, GPX and FIT courses with climbs and turns as cues, and your predicted pace for the Virtual Partner.")], className='ao-feature'),
        ], className='ao-features'),
    ], className='ao-start')


# --- Page layout ---

ROLLING_RESISTANCE_URL = 'https://www.bicyclerollingresistance.com/'


def rolling_resistance_hint(rr_type):
    if rr_type == "Prr":  # Prr values come from the tire tests of bicyclerollingresistance.com (link below the field)
        return "Tire test values: ≤12 W fast, 12–20 W medium, ≥20 W slow"
    return "Typical: 0.002–0.003 race tubulars, 0.003–0.004 performance clinchers, 0.004–0.005 training"


def date_picker(id, today):
    return dcc.DatePickerSingle(id=id, date=today.isoformat(), min_date_allowed='2000-01-01', max_date_allowed=(today + timedelta(days=7)).isoformat(),
                                display_format='YYYY-MM-DD', first_day_of_week=1)  # Monday (browsers expose only the language, not the regional format)


def field(label, component, label_for=None):
    return html.Div([html.Label(label, htmlFor=label_for), component], className='ao-field')


def number(id, value, min=0, max=None):
    """Number field accepting any precision (step 'any'); arrows are hidden in style.css."""
    return dbc.Input(id=id, type='number', value=value, step='any', min=min, max=max, size='sm')


def segmented(id, options, value):
    return dbc.RadioItems(id=id, options=options, value=value, inline=True, class_name='ao-seg',
                          label_class_name='ao-seg-btn', label_checked_class_name='active')


def step(number_, title, children):
    return html.Section([html.Div([html.Span(number_, className='ao-step-no'), html.H2(title)], className='ao-step-head'), *children],
                        className='ao-step')


# --- Nerd mode: model values ---

P = parameters.Parameters
STYLE_G = speedcalculation.CORNERING.get(config.CORNERING, speedcalculation.CORNERING['average'])
WET_ROADS = {'forecast': "Forecast", 'dry': "Dry", 'wet': "Wet"}
NERD_FIELDS = [  # (group, key, label, kind, default, min, max); kind: number, optional (empty allowed), switch, select
    ("Gradient", 'gradient', "Gradient threshold, %", 'number', 5, 0.5, 30),
    ("Wind", 'wind_shear', "Wind shear exponent", 'number', P.wind_shear_exponent, 0, 1),
    ("Wind", 'rider_height', "Rider height, m", 'number', P.rider_height_m, 0.5, 3),
    ("Wind", 'still_air', "Ignore wind (still air)", 'switch', P.still_air, None, None),
    ("Cornering", 'lateral_g', "Max lateral, g", 'number', STYLE_G[0], 0.1, 1.2),
    ("Cornering", 'braking_g', "Max braking, g", 'number', STYLE_G[1], 0.1, 1.2),
    ("Road conditions", 'wet_roads', "Road conditions", 'select', P.wet_roads, None, None),
    ("Road conditions", 'wet_mm', "Rain threshold, mm/h", 'number', P.wet_road_mm_per_h, 0, 50),
    ("Road conditions", 'wet_grip', "Max grip when wet, g", 'number', P.wet_grip_g, 0.1, 1.2),
    ("Road conditions", 'wet_caution', "Cornering when wet, % of dry", 'number', round(P.wet_caution * 100), 10, 100),
    ("Speed limits", 'max_pedalling', "Pedalling up to, km/h", 'number', P.max_pedalling_speed_kmh, 20, 120),
    ("Speed limits", 'max_speed', "Top speed, km/h", 'number', P.max_speed_kmh, 20, 150),
    ("Drivetrain", 'efficiency', "Efficiency, %", 'number', round(P.drivetrain_efficiency * 100), 80, 100),
    ("Group riding", 'group_on', "Ride in a group", 'switch', False, None, None),
    ("Group riding", 'group_size', "Riders", 'number', 4, 2, 200),
    ("Group riding", 'front_share', "Time at the front, % (empty: equal turns)", 'optional', None, 0, 100),
    ("Group riding", 'drafting', "Drag reduction in slipstream, %", 'number', round((1 - P.drafting_factor) * 100), 0, 80),
    ("Group riding", 'draft_climbs', "Drafting uphill", 'switch', P.draft_on_climbs, None, None),
    ("Group riding", 'echelon_wind', "Echelon warning from cross wind, m/s", 'number', P.echelon_crosswind_ms, 0, 20),
    ("Group riding", 'echelon_yaw', "… and yaw, °", 'number', P.echelon_yaw_deg, 0, 90),
    ("Group riding", 'echelon_m', "… over at least, m", 'number', P.echelon_min_m, 0, 10000),
    ("Sprinting out of corners", 'sprint_power', "Power, W (empty: off)", 'optional', P.sprint_power_w, 0, 2000),
    ("Sprinting out of corners", 'sprint_s', "At most, s", 'number', P.sprint_s, 1, 60),
    ("Sprinting out of corners", 'sprint_loss', "Min. corner speed loss, km/h", 'number', P.sprint_min_loss_kmh, 0, 50),
    ("Elevation", 'file_elevation', "Keep elevation from the uploaded file", 'switch', P.file_elevation, None, None),
    ("Elevation", 'tunnels', "Correct tunnels and bridges", 'switch', P.tunnel_correction, None, None),
]
NERD_INFO = {  # Field -> tooltip
    'gradient': "Uphill power and CdA from this gradient, downhill from minus this gradient",
    'wind_shear': "Wind decrease towards the ground; higher in sheltered terrain",
    'rider_height': "Torso height, where the wind acts",
    'lateral_g': "Follows the cornering style unless changed",
    'braking_g': "Follows the cornering style unless changed",
    'wet_roads': "Forecast: wet where it rains more than the threshold",
    'wet_mm': "Rain in the hour before passing",
    'wet_grip': "Upper limit of lateral and braking acceleration when wet",
    'wet_caution': "Share of the dry lateral and braking values used when wet",
    'max_pedalling': "No pedalling above this speed",
    'max_speed': "Speed never exceeded, e.g. on descents",
    'efficiency': "Share of the power reaching the rear wheel",
    'front_share': "Empty: same share for every rider",
    'drafting': "Lower CdA behind other riders",
    'draft_climbs': "Off: no drafting from the gradient threshold up",
    'group_on': "Same average power, less drag in the group",
    'echelon_wind': "Lists stretches where the group might split (needs the weather forecast)",
    'sprint_power': "Power out of corners, if higher than the normal power",
    'sprint_s': "Ends earlier once back at steady speed",
    'sprint_loss': "Only after corners slowing down by at least this",
    'file_elevation': "Elevation models only for gaps",
    'tunnels': "Elevation interpolated through tunnels and over bridges",
}
GROUP_KEYS = ('group_size', 'front_share', 'drafting', 'draft_climbs', 'echelon_wind', 'echelon_yaw', 'echelon_m')
NERD_LINKS = {'wind_shear': "https://en.wikipedia.org/wiki/Wind_gradient"}
NERD_DEFAULTS = {key: default for _, key, _, _, default, _, _ in NERD_FIELDS}
NERD_MODEL = {  # Field -> (Parameters attribute, factor)
    'gradient': ('gradient_threshold', 0.01), 'wind_shear': ('wind_shear_exponent', 1), 'rider_height': ('rider_height_m', 1),
    'still_air': ('still_air', 1), 'wet_roads': ('wet_roads', 1), 'wet_mm': ('wet_road_mm_per_h', 1), 'wet_grip': ('wet_grip_g', 1),
    'wet_caution': ('wet_caution', 0.01), 'max_pedalling': ('max_pedalling_speed_kmh', 1), 'max_speed': ('max_speed_kmh', 1),
    'efficiency': ('drivetrain_efficiency', 0.01), 'group_size': ('group_size', 1), 'front_share': ('front_share', 0.01),
    'draft_climbs': ('draft_on_climbs', 1), 'echelon_wind': ('echelon_crosswind_ms', 1), 'echelon_yaw': ('echelon_yaw_deg', 1),
    'echelon_m': ('echelon_min_m', 1), 'sprint_power': ('sprint_power_w', 1), 'sprint_s': ('sprint_s', 1),
    'sprint_loss': ('sprint_min_loss_kmh', 1), 'file_elevation': ('file_elevation', 1), 'tunnels': ('tunnel_correction', 1),
}


def nerd_defaults(cornering):
    """Field defaults, cornering fields from the cornering style."""
    style = speedcalculation.CORNERING.get(cornering, STYLE_G)
    return {**NERD_DEFAULTS, 'lateral_g': style[0], 'braking_g': style[1]}


def nerd_unused(values):
    """Fields that do not apply: hidden by the group riding switch or the road conditions."""
    roads = values.get('wet_roads', P.wet_roads)
    return ((() if values.get('group_on') else GROUP_KEYS) + (() if roads == 'forecast' else ('wet_mm',))
            + (('wet_grip', 'wet_caution') if roads == 'dry' else ()))


def nerd_model(values, cornering=config.CORNERING):
    """Model values, changed fields [(label, value)] and invalid fields from the nerd fields {key: value}."""
    model, changed, invalid = {}, [], []
    defaults = nerd_defaults(cornering)
    unused = nerd_unused(values)
    for _, key, label, kind, _, low, high in NERD_FIELDS:
        if key in unused:
            continue
        default = defaults[key]
        value = values.get(key, default)
        if kind == 'number' and value is None:
            invalid.append(label)
            continue
        if value != default:
            changed.append((label.split(' (')[0], WET_ROADS.get(value, value) if kind == 'select' else ("on" if value is True else "off" if value is False else value)))
        if key in NERD_MODEL:
            attribute, factor = NERD_MODEL[key]
            model[attribute] = value * factor if isinstance(value, (int, float)) and not isinstance(value, bool) and factor != 1 else value
    if values.get('group_on') and values.get('drafting') is not None:
        model['drafting_factor'] = 1 - values['drafting'] / 100
    lateral, braking = values.get('lateral_g', defaults['lateral_g']), values.get('braking_g', defaults['braking_g'])
    if None not in (lateral, braking) and (lateral, braking) != (defaults['lateral_g'], defaults['braking_g']):
        model['cornering_g'] = (lateral, braking)
    model['group_size'] = round(model.get('group_size', 1))
    return model, changed, invalid


def nerd_label(key, label):
    """Field label, with tooltip where there is an explanation."""
    return help_label(label, NERD_INFO[key], f'nerd-help-{key}', NERD_LINKS.get(key)) if key in NERD_INFO else label


def nerd_step():
    rows, group = [], None
    for name, key, label, kind, default, low, high in NERD_FIELDS:
        if name != group:
            rows.append(html.Span(name, className='ao-label ao-nerd-group'))
            group = name
        field_id = {'type': 'nerd', 'key': key}
        if kind == 'switch':
            control = [dbc.Switch(id=field_id, label=nerd_label(key, label), value=default)]
        else:
            control = [html.Label(nerd_label(key, label)),
                       dbc.Select(id=field_id, size='sm', value=default, options=[{'label': text, 'value': value} for value, text in WET_ROADS.items()])
                       if kind == 'select' else dbc.Input(id=field_id, type='number', value=default, step='any', min=low, max=high, size='sm')]
        rows.append(html.Div([*control, html.Span(id={'type': 'nerd-default', 'key': key}, className='ao-nerd-default')],
                             id={'type': 'nerd-field', 'key': key}, className='ao-field'))
    return step("4", "For nerds", [
        dbc.Switch(id='nerd-on', label="Nerd mode", value=False),
        dbc.Collapse(id='nerd-panel', is_open=False, children=html.Div([
            *rows,
            html.Button("Reset to defaults", id='nerd-reset', className='ao-link', n_clicks=0),
        ], className='ao-nerd-fields')),
        dcc.Store(id='nerd-defaults', data=NERD_DEFAULTS),
    ])


def rail():
    today = date.today()
    return html.Aside([
        html.Div(html.Button("↑", id='rail-up', className='ao-more', title="More options above", **{'aria-label': "More options above"}),
                 className='ao-rail-top'),
        html.Div(id='link-status'),
        step("1", "Route", [
            segmented('input-method', ["Upload file", "RideWithGPS link"], "Upload file"),
            html.Div(id='upload-section', children=[
                dcc.Upload(id='upload', accept='.tcx,.gpx,.fit', max_size=MAX_UPLOAD_BYTES, className='ao-dropzone',
                           children=html.Div(["Drop a TCX, GPX or FIT file or ", html.U("select one")])),
                html.Div("Maximum file size: 10 MB", className='ao-hint'),
            ]),
            html.Div(id='url-section', hidden=True, children=[
                dbc.Input(id='url', placeholder="https://ridewithgps.com/routes/12345678?privacy_code=…", size='sm'),
            ]),
            html.Div(id='route-status'),
            html.Button("Or try the sample route", id='try-sample-rail', className='ao-link', n_clicks=0),
            dbc.Checkbox(id='course-rename', label="Rename course for the head unit", value=False),
            dbc.Input(id='course-name', placeholder="Beautiful Ride", size='sm', maxLength=tcx_writer.MAX_COURSE_NAME_LEN, style={'display': 'none'}),
        ]),
        step("2", "Rider", [
            # Bike presets: kept, but hidden for now
            html.Div(segmented('rider-preset', list(RIDER_PRESETS), 'Road'), hidden=True),
            html.Div([html.Div([html.Span("Power", className='ao-label'), html.Span("W", className='ao-hint')], className='ao-unit-row'),
                      html.Div([field("Flat", number('power-flat', DEFAULTS['power'][0], max=3000), 'power-flat'),
                                field("Uphill", number('power-up', DEFAULTS['power'][1], max=3000), 'power-up'),
                                field("Downhill", number('power-down', DEFAULTS['power'][2], max=3000), 'power-down')], className='ao-fields')]),
            html.Div([html.Div([html.Span("CdA", className='ao-label'), html.Span("m²", className='ao-hint')], className='ao-unit-row'),
                      html.Div([field("Flat", number('cda-flat', DEFAULTS['cda'][0], max=1), 'cda-flat'),
                                field("Uphill", number('cda-up', DEFAULTS['cda'][1], max=1), 'cda-up'),
                                field("Downhill", number('cda-down', DEFAULTS['cda'][2], max=1), 'cda-down')], className='ao-fields')]),
            field("System weight, kg (bike, accessories and rider)", number('weight', DEFAULTS['weight'], max=200), 'weight'),
            html.Div([
                html.Label(help_label(html.Span("Rolling resistance coefficient (Crr)", id='rr-label'),
                                      html.Span(rolling_resistance_hint("Crr"), id='rr-hint'), 'help-rr'), htmlFor='rr-value'),
                html.Div([segmented('rr-type', ["Crr", "Prr"], "Crr"), number('rr-value', DEFAULTS['crr'])], className='ao-rr'),
                html.Span(["Prr values: ", html.A("bicyclerollingresistance.com", href=ROLLING_RESISTANCE_URL, target='_blank',
                                                  rel='noopener noreferrer')], id='rr-source', className='ao-hint', hidden=True),
            ], className='ao-field'),
            html.Div([
                html.Label(help_label("Cornering style", html.Span(CORNERING_HINTS.get(config.CORNERING, ''), id='cornering-hint'),
                                      'help-cornering'), htmlFor='cornering'),
                dbc.Select(id='cornering', size='sm', value=config.CORNERING, options=[
                    {'label': label, 'value': value} for value, label in CORNERING_LEVELS.items()]),
            ], className='ao-field'),
        ]),
        step("3", "Options", [
            dbc.Switch(id='climbs', label="Detect climbs", value=True),
            dbc.Switch(id='weather-on', label="Weather forecast", value=False),
            html.Div(id='start-time-section', hidden=True, children=[html.Div([
                field(help_label("Start date", "Up to 7 days ahead, or a past date", 'help-start-date'),
                      date_picker('start-date', today)),
                field("Local start time (24 h)", dbc.Input(id='start-time', type='text', placeholder='HH:MM', size='sm'), 'start-time'),  # A native time input follows the browser language
            ], className='ao-fields two'),
                dbc.Switch(id='terrain-shadow', label="Calculate terrain shadow", value=False)]),  # Opt-in: faster without
        ]),
        nerd_step(),
        html.Div([html.Button("↓", id='rail-down', className='ao-more', title="More options below", **{'aria-label': "More options below"}),
                  dbc.Button([html.Span(className='spinner-border spinner-border-sm ao-busy'), html.Span("Analyze route", className='ao-idle'),
                              html.Span("Analyzing…", className='ao-busy')], id='analyze', color='primary', className='ao-analyze'),
                  share_section()], className='ao-analyze-bar'),  # Always in view
    ], className='ao-rail', id='setup', **{'aria-label': 'Setup'})


# --- Settings link ---
# The chosen settings as query parameters (built in the browser, see the clientside callback "Settings link"), e.g.
# ?power=205,240,180&cda=0.32,0.3,0.34&weight=78&crr=0.004&corner=average. Opening such a link fills in the setup;
# nothing is stored in the browser or on the server, and the analysis is not started.

SHARE_GROUPS = [('rider', "Rider: power, CdA, weight, rolling resistance, cornering"),
                ('options', "Options: climbs, weather, terrain shadow"),
                ('time', "Start time"), ('date', "Start date"),
                ('route', "Route: RideWithGPS link, course name"), ('nerd', "For nerds: changed model values")]
LINK_DISCLAIMER = ("The link contains these values in plain text: anyone who has it can see them, and like any web address "
                   "it may appear in server logs.")


def share_section():
    return html.Div([
        html.Button("Save/share settings", id='share-toggle', className='ao-link', n_clicks=0),
        dbc.Collapse(id='share-panel', is_open=False, children=html.Div([
            html.Span("Include", className='ao-label'),
            dbc.Checklist(id='share-groups', value=['rider'], options=[{'label': label, 'value': value} for value, label in SHARE_GROUPS]),
            html.Div([dbc.Input(id='share-link', readonly=True, size='sm', name='settings-link'),
                      dcc.Clipboard(target_id='share-link', className='ao-copy', title="Copy link")], className='ao-share-row'),
            html.Div(id='share-warning', className='ao-error'),
            html.Div("Bookmark the link to keep these settings, or send it to share them.", className='ao-hint'),
            html.Div(LINK_DISCLAIMER, className='ao-hint'),
        ], className='ao-share')),
    ], className='ao-share-wrap')


def link_number(text, count, low, high):
    """count comma-separated numbers within [low, high] (whole numbers as int), or None."""
    try:
        values = [float(part) for part in text.split(',')]
    except ValueError:
        return None
    if len(values) != count or not all(low <= value <= high for value in values):
        return None
    values = [int(value) if value == int(value) else value for value in values]
    return values if count > 1 else values[0]


def parse_settings_link(search):
    """Settings from the query string of a settings link: ({rail field: value}, [ignored parameters])."""
    query = {key: values[0].strip() for key, values in parse_qs((search or '').lstrip('?')).items()}
    values, ignored = {}, []

    def take(key, value):
        if value is None:
            ignored.append(key)
        return value

    if 'power' in query and (power := take('power', link_number(query['power'], 3, 0, 3000))):
        values.update({'power-flat': power[0], 'power-up': power[1], 'power-down': power[2]})
    if 'cda' in query and (cda := take('cda', link_number(query['cda'], 3, 0, 1))):
        values.update({'cda-flat': cda[0], 'cda-up': cda[1], 'cda-down': cda[2]})
    if 'weight' in query and (weight := take('weight', link_number(query['weight'], 1, 1, 200))):
        values['weight'] = weight
    if 'prr' in query and (prr := take('prr', link_number(query['prr'], 1, 0, 300))) is not None:
        values['prr'] = prr
    elif 'crr' in query and (crr := take('crr', link_number(query['crr'], 1, 0, 0.1))) is not None:
        values['crr'] = crr
    if 'corner' in query and take('corner', query['corner'] if query['corner'] in CORNERING_LEVELS else None):
        values['cornering'] = query['corner']
    for key, field_id in (('climbs', 'climbs'), ('weather', 'weather-on'), ('shadow', 'terrain-shadow')):
        if key in query and take(key, query[key] if query[key] in ('0', '1') else None):
            values[field_id] = query[key] == '1'
    if 'time' in query and (start_time := take('time', parse_time(query['time']))):
        values['start-time'] = start_time.strftime('%H:%M')
    if 'date' in query:
        try:
            start_date = date.fromisoformat(query['date'])
        except ValueError:
            start_date = None
        if valid_date := take('date', start_date if start_date and date(2000, 1, 1) <= start_date <= date.today() + timedelta(days=7) else None):
            values['start-date'] = valid_date.isoformat()
    if ('start-time' in values or 'start-date' in values) and 'weather-on' not in values:
        values['weather-on'] = True  # A start time is only of use with the weather forecast
    route = urlparse(query.get('route', ''))
    if 'route' in query and take('route', query['route'] if route.scheme in ('https', 'http') and route.hostname in ('ridewithgps.com', 'www.ridewithgps.com')
                                 and RWGPS_URL.search(query['route']) else None):
        values.update({'input-method': "RideWithGPS link", 'url': query['route']})
    if 'name' in query and take('name', query['name'][:tcx_writer.MAX_COURSE_NAME_LEN] or None):
        values.update({'course-rename': True, 'course-name': query['name'][:tcx_writer.MAX_COURSE_NAME_LEN]})
    nerd = {}
    for _, key, _, kind, _, low, high in NERD_FIELDS:
        if (name := f'n_{key}') in query:
            raw = query[name]
            value = ({'1': True, '0': False}.get(raw) if kind == 'switch' else raw if kind == 'select' and raw in WET_ROADS
                     else None if kind == 'select' else link_number(raw, 1, low, high))
            if value is None:
                ignored.append(name)
            else:
                nerd[key] = value
    if nerd or query.get('nerd') == '1':
        values.update({'nerd-on': True, 'nerd': nerd})
    return values, ignored


def header():
    version_backend, _ = utilities.get_version()
    return html.Header(html.Div([
        html.A([html.Img(src=LOGO, alt=""), html.Span("AerOracle", className='ao-brand-name'),
                html.Span("Ride time, wind & weather for your route", className='ao-brand-tag')], href='/', className='ao-brand'),
        html.Nav([dbc.Button("About", id='open-about', color='link'), dbc.Button("Data sources", id='open-sources', color='link'),
                  dbc.Button("Legal notice", id='open-legal', color='link')], className='ao-topnav'),
        html.Span(f"v{version_backend}", className='ao-version'),
    ], className='ao-topbar-inner'), className='ao-topbar')


def modal(id, title, markdown):
    return dbc.Modal(id=id, size='lg', scrollable=True, children=[
        dbc.ModalHeader(dbc.ModalTitle(title)),
        dbc.ModalBody(dcc.Markdown(markdown, dangerously_allow_html=True, link_target='_blank')),
    ])


def serve_layout():
    version_backend, version_frontend = utilities.get_version()
    osm_data_date = utilities.get_osm_data_date()
    osm_info = f" · OSM data as of {osm_data_date}" if osm_data_date else ""
    return html.Div([
        header(),
        html.Div([
            rail(),
            html.Div([html.Div(id='progress', hidden=True, className='ao-progress'),
                      html.Main(id='results', children=start_page())], className='ao-main'),
        ], className='ao-shell'),
        html.Footer(["AerOracle by SARcycle",
                     *([" · ", html.A("Source code", href=config.SOURCE_URL, target='_blank', rel='noopener')] if config.SOURCE_URL else []),
                     " · Developed for cycling nerds just like me", html.Br(),
                     f"Backend {version_backend} · Frontend {version_frontend}{osm_info}"],
                    className='ao-footer'),
        modal('about-modal', "About AerOracle", ABOUT + SOURCE_CODE),
        modal('sources-modal', "Data sources", DATA_SOURCES),
        modal('legal-modal', "Legal notice", (APP_DIR / 'legal_notice.md').read_text()),
        dcc.Store(id='analysis-key'),
        dcc.Store(id='sample-request'),
        dcc.Store(id='job'),  # {'id': ..., 'example': ...} of the analysis started last
        dcc.Interval(id='progress-poll', interval=500, disabled=True),
        dcc.Store(id='theme'),  # 'light' or 'dark', from the system setting (theme.js)
        dcc.Interval(id='page-loaded', interval=200, max_intervals=1),  # Fires once after loading: default start time
        dcc.Store(id='hover-sync-dummy'),
        dcc.Store(id='map-color-dummy'),
        dcc.Store(id='print-dummy'),
        dcc.Download(id='download'),
        dcc.Location(id='location', refresh=False),  # Settings link: its query string
    ])


app = dash.Dash(
    __name__,
    title="AerOracle - Aerodynamic Cycling Modeling Tool",
    assets_folder=str(APP_DIR / 'dash_assets'),  # Not "assets": that is the name of a project module
    meta_tags=[{'name': 'robots', 'content': 'noindex, nofollow'}, {'name': 'googlebot', 'content': 'noindex, nofollow'}],
    suppress_callback_exceptions=True,  # Result components are created by callbacks
    compress=True,  # gzip responses (flask-compress): the analysis result is ~1 MB of JSON
)
app.layout = serve_layout
server = app.server  # For gunicorn


def warm_up():
    """
    At start: load the libraries imported only during an analysis, fill the per-process caches (time zones, OSM
    outline bounds).
    """
    start = time.time()
    try:
        import astral.sun, pyogrio.raw, shapely, srtm, statsmodels.api  # noqa: F401
        utilities.timezone_finder()
        outlines = Path(config.DATA_DIR or '') / 'GeoData' / 'OSM' / 'countries' / 'outlines'
        if config.DATA_DIR and outlines.exists():
            folder = os.path.realpath(outlines)  # The same key as in tunnels_bridges.find_osm_country
            tunnels_bridges.outline_bounds(folder, os.stat(folder).st_mtime)
    except Exception as e:  # Never prevent the start
        print(f'- Warm-up incomplete: {e}')
    print(f'- Warm-up done in {time.time() - start:.1f} s')


warm_up()


@server.route('/robots.txt')
def robots_txt():
    return (APP_DIR / 'robots.txt').read_text(), 200, {'Content-Type': 'text/plain'}


# --- Callbacks ---

@app.callback(Output('upload-section', 'hidden'), Output('url-section', 'hidden'), Input('input-method', 'value'))
def toggle_input_method(method):
    return method != "Upload file", method == "Upload file"


@app.callback(Output('route-status', 'children'), Input('upload', 'filename'), Input('url', 'value'), Input('input-method', 'value'),
              State('upload', 'contents'))
def show_route_status(filename, url, method, contents):
    if method == "Upload file":
        if not filename or not contents:
            return None
        size_mb = len(contents.split(',', 1)[-1]) * 3 / 4 / 1024 / 1024
        return html.Div([html.B(filename), html.Span(f"{size_mb:.2f} MB, ready to analyze")], className='ao-routechip')
    if not url:
        return None
    match = RWGPS_URL.search(url)
    if "ridewithgps.com" not in url or not match:
        return html.Div("Please enter a RideWithGPS route or trip link, e.g. https://ridewithgps.com/routes/12345678", className='ao-error')
    return html.Div([html.B(f"RideWithGPS {match.group(1)[:-1]} {match.group(2)}"), html.Span("ready to analyze")], className='ao-routechip')


@app.callback(Output('course-name', 'style'), Input('course-rename', 'value'))
def toggle_course_name(rename):
    return {} if rename else {'display': 'none'}


@app.callback(Output('start-time-section', 'hidden'), Input('weather-on', 'value'))
def toggle_start_time(weather_on):
    return not weather_on


@app.callback(Output('cda-flat', 'value'), Output('cda-up', 'value'), Output('cda-down', 'value'),
              Output('rr-value', 'value', allow_duplicate=True), Input('rider-preset', 'value'), State('rr-type', 'value'),
              prevent_initial_call=True)
def apply_rider_preset(preset, rr_type):
    values = RIDER_PRESETS[preset]
    return *values['cda'], round(values['crr'] * PRR_PER_CRR, 1) if rr_type == "Prr" else values['crr']


@app.callback(Output('rr-value', 'value'), Output('rr-label', 'children'), Output('rr-hint', 'children'), Output('rr-source', 'hidden'),
              Input('rr-type', 'value'), State('rr-value', 'value'), prevent_initial_call=True)
def convert_rolling_resistance(rr_type, value):
    """Convert the entered value when switching between Crr and Prr."""
    if rr_type == "Prr":
        return (round(value * PRR_PER_CRR, 1) if value is not None else None, "Rolling resistance power at 8 m/s (Prr), W",
                rolling_resistance_hint("Prr"), False)
    return (round(value / PRR_PER_CRR, 5) if value is not None else None, "Rolling resistance coefficient (Crr)",
            rolling_resistance_hint("Crr"), True)


@app.callback(Output('cornering-hint', 'children'), Input('cornering', 'value'))
def cornering_hint(level):
    return CORNERING_HINTS.get(level, CORNERING_HINTS[config.CORNERING if config.CORNERING in CORNERING_HINTS else 'average'])


for modal_id, button_id in (('about-modal', 'open-about'), ('sources-modal', 'open-sources'), ('legal-modal', 'open-legal')):
    app.callback(Output(modal_id, 'is_open'), Input(button_id, 'n_clicks'), prevent_initial_call=True)(lambda n_clicks: True)


def parse_time(text):
    """24 h time from 'HH:MM' (also '9:15', '0915', '9.15', '9h15'); None if invalid."""
    match = re.fullmatch(r'\s*(\d{1,2})[:.h]?(\d{2})\s*', text or '')
    if not match or int(match.group(1)) > 23 or int(match.group(2)) > 59:
        return None
    return datetime.strptime(f'{match.group(1)}:{match.group(2)}', '%H:%M').time()


@app.callback(Output('start-time', 'invalid'), Input('start-time', 'value'))
def validate_start_time(text):
    return bool(text) and parse_time(text) is None


# "Try a sample route" exists twice (start page and rail); the start page button disappears with the first result
@app.callback(Output('sample-request', 'data'), Input('try-sample', 'n_clicks'), prevent_initial_call=True)
def request_sample_from_start_page(n_clicks):
    return time.time() if n_clicks else dash.no_update


@app.callback(Output('sample-request', 'data', allow_duplicate=True), Input('try-sample-rail', 'n_clicks'), prevent_initial_call=True)
def request_sample_from_rail(n_clicks):
    return time.time() if n_clicks else dash.no_update


JOB_ID = re.compile(r'[a-z0-9]{6,40}')

dash.clientside_callback(  # Start an analysis: new job id, show the progress panel, poll it; one at a time
    """
    function (nClicks, sampleRequest, running) {
        if (running) {
            return Array(5).fill(window.dash_clientside.no_update);
        }
        const triggered = window.dash_clientside.callback_context.triggered;
        const example = triggered.length > 0 && triggered[0].prop_id.startsWith('sample-request');
        const id = Date.now().toString(36) + Math.random().toString(36).slice(2, 10);
        return [{id: id, example: example}, false, false, 'Starting the analysis', true];
    }
    """,
    Output('job', 'data'), Output('progress-poll', 'disabled', allow_duplicate=True), Output('progress', 'hidden', allow_duplicate=True),
    Output('progress', 'children', allow_duplicate=True), Output('analyze', 'disabled', allow_duplicate=True),
    Input('analyze', 'n_clicks'), Input('sample-request', 'data'), State('analyze', 'disabled'),
    prevent_initial_call=True,
)


@app.callback(Output('progress', 'children'), Input('progress-poll', 'n_intervals'), State('job', 'data'), prevent_initial_call=True)
def show_progress(n_intervals, job):
    status = PROGRESS.status(job['id']) if job and JOB_ID.fullmatch(str(job.get('id', ''))) else None
    return progress_panel(*status) if status else dash.no_update


@app.callback(
    Output('results', 'children'), Output('analysis-key', 'data'),
    Output('weather-on', 'value'), Output('start-date', 'date'), Output('start-time', 'value'), Output('climbs', 'value'),
    Output('terrain-shadow', 'value'), Output('progress-poll', 'disabled'), Output('progress', 'hidden'), Output('analyze', 'disabled'),
    Input('job', 'data'),
    State('input-method', 'value'), State('upload', 'contents'), State('upload', 'filename'), State('url', 'value'),
    State('course-rename', 'value'), State('course-name', 'value'),
    State('power-flat', 'value'), State('power-up', 'value'), State('power-down', 'value'),
    State('weight', 'value'), State('cda-flat', 'value'), State('cda-up', 'value'), State('cda-down', 'value'),
    State('rr-type', 'value'), State('rr-value', 'value'), State('cornering', 'value'), State('climbs', 'value'),
    State('weather-on', 'value'), State('start-date', 'date'), State('start-time', 'value'), State('terrain-shadow', 'value'),
    State('theme', 'data'), State('nerd-on', 'value'), State({'type': 'nerd', 'key': ALL}, 'value'), State({'type': 'nerd', 'key': ALL}, 'id'),
    prevent_initial_call=True,
)
def run_analysis(job, *inputs):
    if not job or not JOB_ID.fullmatch(str(job.get('id', ''))):
        return (dash.no_update,) * 7 + (True, True, False)
    PROGRESS.start(job['id'])
    try:
        return analysis_outputs(bool(job.get('example')), *inputs) + (True, True, False)  # Done: stop polling, hide the progress panel, enable the button
    finally:
        PROGRESS.finish()


def analysis_outputs(example, input_method, upload_contents, upload_filename, url, course_rename, course_name,
                     power_flat, power_up, power_down, weight, cda_flat, cda_up, cda_down,
                     rr_type, rr_value, cornering, climbs, weather_on, start_date, start_time, terrain_shadow, theme,
                     nerd_on=False, nerd_values=(), nerd_ids=()):
    """Outputs of run_analysis except for the progress panel: results, analysis key and the rail values for the example."""
    unchanged = (dash.no_update,) * 5

    def error(message):
        return (html.Div(dbc.Alert(message, color='danger'), className='ao-results'), None, *unchanged)

    if example:  # Sample route: the stage day and climbs, with the rider parameters as entered
        upload_contents, url, climbs, weather_on, terrain_shadow = None, None, True, True, True
        start_date, start_time = EXAMPLE_START.date().isoformat(), EXAMPLE_START.strftime('%H:%M')
        rail_update = (True, start_date, start_time, True, True)
    else:
        rail_update = unchanged
        if input_method == "Upload file":
            url = None
            if not upload_contents:
                return error("Please upload a route file or enter a RideWithGPS link first.")
        else:
            upload_contents = None
            if not url:
                return error("Please upload a route file or enter a RideWithGPS link first.")

    # Empty is also what the browser passes for a value outside the field's limits (min, max)
    power, cda = "0 to 3000 W", "0 to 1 m²"
    fields = [("Power, flat", power_flat, power), ("Power, uphill", power_up, power), ("Power, downhill", power_down, power),
              ("System weight", weight, "0 to 200 kg"), ("CdA, flat", cda_flat, cda), ("CdA, uphill", cda_up, cda),
              ("CdA, downhill", cda_down, cda), (rr_type, rr_value, "at least 0" if rr_type == "Crr" else "at least 0 W")]
    invalid = [f"{name} ({rule})" for name, value, rule in fields if value is None]
    model, nerd_changed, nerd_invalid = nerd_model({field['key']: value for field, value in zip(nerd_ids, nerd_values)}, cornering) if nerd_on else ({}, [], [])
    invalid += [f"{name} (for nerds)" for name in nerd_invalid]
    if len(invalid) == 1:
        return error(f"Please check {invalid[0]}: the field is empty or the value is outside this range.")
    if invalid:
        return error(f"Please check {'; '.join(invalid)}. These fields are empty or their values are outside these ranges.")

    start = None
    if weather_on:
        clock = parse_time(start_time)
        if not start_date or clock is None:
            return error("Please enter the start date and time (24 h, HH:MM) for the weather forecast.")
        start = datetime.combine(date.fromisoformat(start_date), clock)  # Local time at the route start

    power_flat, power_up, power_down = (round(power) for power in (power_flat, power_up, power_down))  # Whole watts
    settings = dict(power_flat=power_flat, power_up=power_up, power_down=power_down, weight=weight,
                    cda_flat=cda_flat, cda_up=cda_up, cda_down=cda_down, rr_type=rr_type,
                    crr=rr_value if rr_type == "Crr" else rr_value / PRR_PER_CRR, climbs=climbs, start_time=start,
                    terrain_shadow=bool(terrain_shadow and start),
                    cornering=cornering if cornering in CORNERING_LEVELS else config.CORNERING,
                    weather_file=str(EXAMPLE_WEATHER) if example and EXAMPLE_WEATHER.exists() else None,
                    nerd=bool(nerd_on), model=model, nerd_changed=nerd_changed)

    key = uuid.uuid4().hex
    route_path = None
    data = None
    if not ANALYSIS_SLOTS.acquire(blocking=False):
        print("- Waiting for a free slot (other analyses are running)")
        ANALYSIS_SLOTS.acquire()
    try:
        cleanup_work_dir()
        route_path, file_stem = save_route(key, upload_contents, upload_filename, url, example=example)
        args, data = analyze(route_path, settings)
        route_path.unlink(missing_ok=True)  # The route itself is not kept
        print("- Writing TCX file")  # GPX and FIT: converted on download
        write_outputs(key, data, course_name if course_rename else None)
        if settings.get('nerd'):
            write_csv(key, args, data)
        name = download_name(file_stem, course_name if course_rename else None)
        (WORK_DIR / key / 'name.txt').write_text(name)
        log_analysis(data, success=True)
        print("- Preparing the results")
        layout = results_layout(key, args, data, settings, theme=theme if theme in plot_interactive.THEMES else 'light',
                                title=course_name if course_rename and course_name else file_stem.replace('_', ' '))
        return (layout, key, *rail_update)
    except AnalysisError as e:
        shutil.rmtree(WORK_DIR / key, ignore_errors=True)
        return error(str(e))
    except Exception as e:
        shutil.rmtree(WORK_DIR / key, ignore_errors=True)
        log_analysis(data, success=False)
        traceback.print_exc()  # Server log
        return error(f"An error occurred during the analysis: {e}")
    finally:
        ANALYSIS_SLOTS.release()
        if route_path is not None:
            route_path.unlink(missing_ok=True)


@app.callback(Output('download', 'data'), Output('download-message', 'children'),
              Input('download-tcx-button', 'n_clicks'), Input('download-gpx-button', 'n_clicks'), Input('download-fit-button', 'n_clicks'),
              State('analysis-key', 'data'), prevent_initial_call=True)
def download(tcx_clicks, gpx_clicks, fit_clicks, key):
    # Dash also calls this when a new analysis inserts the buttons (n_clicks 0): only react to real clicks
    clicks = {'download-tcx-button': tcx_clicks, 'download-gpx-button': gpx_clicks, 'download-fit-button': fit_clicks}
    if not clicks.get(dash.ctx.triggered_id):
        return dash.no_update, dash.no_update
    suffix = {'download-gpx-button': '.gpx', 'download-fit-button': '.fit'}.get(dash.ctx.triggered_id, '.tcx')
    folder = WORK_DIR / key if key and re.fullmatch(r'[0-9a-f]{32}', key) else None
    if folder is None or not (folder / 'route.tcx').exists():
        return dash.no_update, dbc.Alert("The processed files are no longer available (deleted after 30 minutes). Please analyze the route again.",
                                         color='warning', className='mt-2 mb-0')
    path = folder / 'route.tcx' if suffix == '.tcx' else converted_file(folder, suffix)
    if path is None:
        return dash.no_update, dbc.Alert(f"The {suffix[1:].upper()} file could not be created (needs gpsbabel 1.10 or newer). "
                                         "The TCX file contains the same course.", color='warning', className='mt-2 mb-0')
    name = (folder / 'name.txt').read_text()
    return dcc.send_file(str(path), filename=f'{name}{suffix}'), None


@app.callback(Output('download-csv', 'data'), Output('download-csv-message', 'children'),
              Input('download-csv-button', 'n_clicks'), State('analysis-key', 'data'), prevent_initial_call=True)
def download_csv(clicks, key):
    if not clicks:
        return dash.no_update, dash.no_update
    folder = WORK_DIR / key if key and re.fullmatch(r'[0-9a-f]{32}', key) else None
    if folder is None or not (folder / 'route.csv').exists():
        return dash.no_update, dbc.Alert("The processed files are no longer available (deleted after 30 minutes). Please analyze the route again.",
                                         color='warning', className='mt-2 mb-0')
    return dcc.send_file(str(folder / 'route.csv'), filename=f"{(folder / 'name.txt').read_text()}.csv"), None


LINK_FIELDS = ['power-flat', 'power-up', 'power-down', 'cda-flat', 'cda-up', 'cda-down', 'weight', 'cornering', 'climbs', 'weather-on',
               'terrain-shadow', 'start-time', 'start-date', 'input-method', 'url', 'course-rename', 'course-name']


@app.callback(
    *[Output(field_id, 'date' if field_id == 'start-date' else 'value', allow_duplicate=True) for field_id in LINK_FIELDS],
    Output('rr-type', 'value', allow_duplicate=True), Output('rr-value', 'value', allow_duplicate=True), Output('link-status', 'children'),
    Output('nerd-on', 'value', allow_duplicate=True), Output({'type': 'nerd', 'key': ALL}, 'value', allow_duplicate=True),
    Input('location', 'search'), State({'type': 'nerd', 'key': ALL}, 'id'),
    prevent_initial_call='initial_duplicate',
)
def load_settings_link(search, nerd_ids):
    """Fill in the setup from a settings link (once, at page load). The analysis is not started."""
    values, ignored = parse_settings_link(search)
    nerd = values.get('nerd', {})
    defaults = nerd_defaults(values.get('cornering', config.CORNERING))
    nerd_values = [nerd.get(field['key'], defaults[field['key']]) for field in nerd_ids] if 'nerd-on' in values else [dash.no_update] * len(nerd_ids)
    if not values and not ignored:
        return (dash.no_update,) * (len(LINK_FIELDS) + 4) + (nerd_values,)
    if 'prr' in values:
        # Switching to Prr converts the field's value from Crr (convert_rolling_resistance): pass the Crr equivalent
        rr_type, rr_value = "Prr", values['prr'] / PRR_PER_CRR
    else:
        rr_type, rr_value = dash.no_update, values.get('crr', dash.no_update)  # The page starts with Crr
    status = [html.B("Settings loaded from the link"),
              html.Span("Check them, then analyze." + (f" Ignored (invalid): {', '.join(ignored)}." if ignored else ""))]
    return (*[values.get(field_id, dash.no_update) for field_id in LINK_FIELDS], rr_type, rr_value,
            html.Div(status, className='ao-linknote'), values.get('nerd-on', dash.no_update), nerd_values)


dash.clientside_callback(  # Nerd mode: show the fields
    "function (on) { return Boolean(on); }",
    Output('nerd-panel', 'is_open'), Input('nerd-on', 'value'),
)

dash.clientside_callback(  # Nerd mode: mark values that differ from the default, show the default
    r"""
    function (value, defaults, id) {
        const norm = (v) => (v === undefined || v === '' ? null : v);
        const v = norm(value), d = norm(defaults[id.key]);
        const same = v === d || (typeof d === 'number' && v !== null && Number(v) === d);
        const names = %s;
        const shown = d === true ? 'on' : d === false ? 'off' : d === null ? 'empty' : (names[d] || String(d));
        return [same ? 'ao-field' : 'ao-field ao-nerd-changed', 'Changed (default: ' + shown + ')'];
    }
    """ % json.dumps(WET_ROADS),
    Output({'type': 'nerd-field', 'key': MATCH}, 'className'), Output({'type': 'nerd-default', 'key': MATCH}, 'children'),
    Input({'type': 'nerd', 'key': MATCH}, 'value'), Input('nerd-defaults', 'data'), State({'type': 'nerd', 'key': MATCH}, 'id'),
)

dash.clientside_callback(  # Nerd mode: rain threshold only by the forecast, wet values not when dry
    "function (roads) { return [roads !== 'forecast', roads === 'dry', roads === 'dry']; }",
    Output({'type': 'nerd-field', 'key': 'wet_mm'}, 'hidden'), Output({'type': 'nerd-field', 'key': 'wet_grip'}, 'hidden'),
    Output({'type': 'nerd-field', 'key': 'wet_caution'}, 'hidden'), Input({'type': 'nerd', 'key': 'wet_roads'}, 'value'),
)

dash.clientside_callback(  # Nerd mode: group fields only when riding in a group
    "function (on) { return Array(%d).fill(!on); }" % len(GROUP_KEYS),
    *[Output({'type': 'nerd-field', 'key': key}, 'hidden') for key in GROUP_KEYS], Input({'type': 'nerd', 'key': 'group_on'}, 'value'),
)

dash.clientside_callback(  # Nerd mode: cornering fields follow the cornering style unless changed
    r"""
    function (style, lateral, braking, defaults) {
        const g = %s[style];
        if (!g) return [window.dash_clientside.no_update, window.dash_clientside.no_update, window.dash_clientside.no_update];
        const keep = (v, d) => v !== null && v !== undefined && v !== '' && Number(v) !== d;
        return [Object.assign({}, defaults, {lateral_g: g[0], braking_g: g[1]}),
                keep(lateral, defaults.lateral_g) ? lateral : g[0], keep(braking, defaults.braking_g) ? braking : g[1]];
    }
    """ % json.dumps(speedcalculation.CORNERING),
    Output('nerd-defaults', 'data'), Output({'type': 'nerd', 'key': 'lateral_g'}, 'value', allow_duplicate=True),
    Output({'type': 'nerd', 'key': 'braking_g'}, 'value', allow_duplicate=True),
    Input('cornering', 'value'), State({'type': 'nerd', 'key': 'lateral_g'}, 'value'), State({'type': 'nerd', 'key': 'braking_g'}, 'value'),
    State('nerd-defaults', 'data'), prevent_initial_call=True,
)


@app.callback(Output({'type': 'nerd', 'key': ALL}, 'value', allow_duplicate=True), Input('nerd-reset', 'n_clicks'),
              State({'type': 'nerd', 'key': ALL}, 'id'), State('nerd-defaults', 'data'), prevent_initial_call=True)
def reset_nerd_fields(clicks, ids, defaults):
    return [defaults.get(field['key'], NERD_DEFAULTS[field['key']]) for field in ids]


dash.clientside_callback(  # Save or share settings: open or close the panel
    "function (nClicks, isOpen) { return !isOpen; }",
    Output('share-panel', 'is_open'), Input('share-toggle', 'n_clicks'), State('share-panel', 'is_open'),
    prevent_initial_call=True,
)

dash.clientside_callback(  # Settings link: the chosen groups as query parameters, in the browser
    r"""
    function (groups, method, pf, pu, pd, cf, cu, cd, weight, rrType, rr, corner, climbs, weatherOn, shadow, time, date, url, rename, name,
              nerdOn, nerdValues, nerdIds, nerdDefaults) {
        groups = groups || [];
        const params = new URLSearchParams();
        const given = (v) => v !== null && v !== undefined && String(v).trim() !== '';
        const set = (key, value) => { if (given(value)) params.set(key, String(value).trim()); };
        const list = (...values) => values.every(given) ? values.join(',') : null;
        if (groups.includes('rider')) {
            set('power', list(pf, pu, pd)); set('cda', list(cf, cu, cd)); set('weight', weight);
            set(rrType === 'Prr' ? 'prr' : 'crr', rr); set('corner', corner);
        }
        if (groups.includes('options')) { set('climbs', climbs ? 1 : 0); set('weather', weatherOn ? 1 : 0); set('shadow', shadow ? 1 : 0); }
        if (groups.includes('time')) set('time', time);
        if (groups.includes('date')) set('date', date);
        const fromLink = method !== 'Upload file';
        const routeOk = fromLink && given(url) && /ridewithgps\.com\/(routes|trips)\/\d+/.test(url);
        if (groups.includes('route') && routeOk) { set('route', url); if (rename) set('name', name); }
        if (groups.includes('nerd') && nerdOn) {  // Only values that differ from the defaults
            params.set('nerd', '1');
            const norm = (v) => (v === undefined || v === '' ? null : v);
            (nerdIds || []).forEach((id, k) => {
                const v = norm(nerdValues[k]), d = norm(nerdDefaults[id.key]);
                if (v === d || (typeof d === 'number' && v !== null && Number(v) === d) || v === null) return;
                params.set('n_' + id.key, v === true ? '1' : v === false ? '0' : String(v));
            });
        }
        const query = params.toString().replace(/%2C/g, ',').replace(/%3A/g, ':');  // Readable; both allowed in a query
        const link = window.location.origin + window.location.pathname + (query ? '?' + query : '');
        const options = [
            {label: 'Rider: power, CdA, weight, rolling resistance, cornering', value: 'rider'},
            {label: 'Options: climbs, weather, terrain shadow', value: 'options'},
            {label: 'Start time', value: 'time'}, {label: 'Start date', value: 'date'},
            {label: fromLink ? 'Route: RideWithGPS link, course name' : 'Route: only for RideWithGPS links, not for uploaded files',
             value: 'route', disabled: !fromLink},
            {label: 'For nerds: changed model values', value: 'nerd', disabled: !nerdOn},
        ];
        const warning = groups.includes('route') && routeOk && /privacy_code/.test(url)
            ? 'The route link contains a privacy code: anyone with this settings link can open your private route.' : null;
        return [link, options, warning];
    }
    """,
    Output('share-link', 'value'), Output('share-groups', 'options'), Output('share-warning', 'children'),
    Input('share-groups', 'value'), Input('input-method', 'value'),
    Input('power-flat', 'value'), Input('power-up', 'value'), Input('power-down', 'value'),
    Input('cda-flat', 'value'), Input('cda-up', 'value'), Input('cda-down', 'value'), Input('weight', 'value'),
    Input('rr-type', 'value'), Input('rr-value', 'value'), Input('cornering', 'value'),
    Input('climbs', 'value'), Input('weather-on', 'value'), Input('terrain-shadow', 'value'),
    Input('start-time', 'value'), Input('start-date', 'date'), Input('url', 'value'), Input('course-rename', 'value'), Input('course-name', 'value'),
    Input('nerd-on', 'value'), Input({'type': 'nerd', 'key': ALL}, 'value'), State({'type': 'nerd', 'key': ALL}, 'id'), State('nerd-defaults', 'data'),
)

dash.clientside_callback(  # System light/dark setting at page load, so the figures are built in the right colors
    dash.ClientsideFunction(namespace='aeroracle', function_name='systemTheme'),
    Output('theme', 'data'),
    Input('theme', 'id'),
)

dash.clientside_callback(  # Default start: the next full or half hour on the visitor's clock (next day after midnight)
    r"""
    function (nIntervals) {
        const link = new URLSearchParams(window.location.search);  // A settings link sets these itself (load_settings_link)
        const keep = window.dash_clientside.no_update;
        const start = new Date();
        start.setSeconds(0, 0);
        start.setMinutes(start.getMinutes() < 30 ? 30 : 60);
        const pad = (n) => String(n).padStart(2, '0');
        return [/^\d{4}-\d{2}-\d{2}$/.test(link.get('date') || '') ? keep : `${start.getFullYear()}-${pad(start.getMonth() + 1)}-${pad(start.getDate())}`,
                /^\s*\d{1,2}[:.h]?\d{2}\s*$/.test(link.get('time') || '') ? keep : `${pad(start.getHours())}:${pad(start.getMinutes())}`];
    }
    """,
    Output('start-date', 'date', allow_duplicate=True), Output('start-time', 'value', allow_duplicate=True),
    Input('page-loaded', 'n_intervals'),
    prevent_initial_call=True,
)

dash.clientside_callback(  # "Color by" menu of the route card, in the browser
    dash.ClientsideFunction(namespace='aeroracle', function_name='recolorMap'),
    Output('map-color-dummy', 'data'),
    Input('map-color', 'value'), State('map-color-options', 'data'),
)

dash.clientside_callback(  # Printout: map and profile as images, then the browser's print dialog
    dash.ClientsideFunction(namespace='aeroracle', function_name='printResults'),
    Output('print-dummy', 'data'),
    Input('print-button', 'n_clicks'), State('map-color-options', 'data'),
    prevent_initial_call=True,
)

dash.clientside_callback(
    dash.ClientsideFunction(namespace='aeroracle', function_name='hoverSync'),
    Output('hover-sync-dummy', 'data'),
    Input('route-map', 'figure'), Input('route-profile', 'figure'),
)

dash.clientside_callback(  # Lower plot of the route card: elevation profile or rider power, in the browser
    dash.ClientsideFunction(namespace='aeroracle', function_name='switchProfile'),
    Output('elevation-view', 'hidden'), Output('power-view', 'hidden'), Output('gradient-legend', 'className'), Output('power-legend', 'className'),
    Input('profile-view', 'value'),
)


if __name__ == '__main__':
    app.run(debug=False)
