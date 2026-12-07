# -*- coding: utf-8 -*-
"""
gee_server.py - server Flask kecil yang menyajikan layer validasi Google Earth Engine
(PM2.5 CAMS, Estimasi PM2.5 AOD, UV Aerosol Index, CO, AOD, true color) sebagai TILE untuk WebGIS Leaflet.

Endpoint:
  GET /api/gee/layers                                      daftar layer + legenda + batas peta + episode
  GET /api/gee/tiles?layer=pm25_cams&tgl=YYYY-MM-DD        URL tile PNG dari GEE
  GET /api/gee/seri?layer=pm25_cams                        rata-rata harian (area luas & Papua Barat) untuk grafik
  GET /api/gee/nilai?layer=pm25_cams&tgl=YYYY-MM-DD&lat=-1.5&lon=132.0   nilai titik saat klik peta
  GET /api/gee/csv?layer=pm25_cams                         unduh tabel deret waktu harian format CSV
"""
import csv
import datetime as dt
import io
import os
import re
import threading
import time
from pathlib import Path

import ee
from flask import Flask, Response, jsonify, request
from flask_cors import CORS

# ======================= KONFIGURASI =======================
PROJECT = os.environ.get('GEE_PROJECT', 'ee-wildansp021')

SA_EMAIL = os.environ.get('GEE_SA_EMAIL')
SA_KEY = os.environ.get('GEE_SA_KEY')

WEBGIS_DIR = None   # contoh: Path(r'C:\Users\Lenovo\Documents\SIG\WEBGIS')
ALLOWED_ORIGINS = os.environ.get('GEE_ORIGINS', '*')

EPISODE = [('2026-08-20', '2026-09-10'), ('2026-09-25', '2026-10-31')]
BOUNDS = [118, -10, 146, 6]                  # W, S, E, N
AOI_SUMBER = [129.5, -4.5, 135.2, 0.5]      # Papua Barat (untuk deret waktu)
TTL_TILE = 3 * 3600
TTL_SERI = 12 * 3600

# Parameter konversi empiris AOD -> PM2.5: PM2.5 = (AOD * 0.001 * 55.0) + 8.0
AOD_SLOPE = 55.0
AOD_INTERCEPT = 8.0

LAYERS = {
    'pm25_cams': {
        'nama': 'PM2.5 Permukaan (ECMWF CAMS)', 'satuan': 'ug/m3',
        'col': 'ECMWF/CAMS/NRT', 'band': 'particulate_matter_d_less_than_25_um_surface',
        'faktor': 1e9,                       # konversi kg/m3 -> ug/m3
        'mask_bawah': 15.0,                  # batas baku mutu harian WHO (15 ug/m3)
        'vis': {'min': 15, 'max': 150, 'palette': ['yellow', 'orange', 'red', 'purple', 'maroon']},
        'skala_hitung': 40000,
        'sumber': 'ECMWF CAMS Global NRT, Google Earth Engine',
    },
    'pm25_aod': {
        'nama': 'Estimasi PM2.5 (MODIS AOD)', 'satuan': 'ug/m3',
        'col': 'MODIS/061/MCD19A2_GRANULES', 'band': 'Optical_Depth_047',
        'faktor': 0.001 * AOD_SLOPE,         # skala asli 0.001 dikali slope regresi
        'offset': AOD_INTERCEPT,             # intercept regresi (+8.0 ug/m3)
        'mask_bawah': 15.0,
        'vis': {'min': 15, 'max': 150, 'palette': ['yellow', 'orange', 'red', 'purple', 'maroon']},
        'skala_hitung': 10000,
        'sumber': 'Estimasi Empiris NASA MODIS MCD19A2 MAIAC, Google Earth Engine',
    },
    'aai': {
        'nama': 'UV Aerosol Index (Sentinel-5P)', 'satuan': 'AAI',
        'col': 'COPERNICUS/S5P/OFFL/L3_AER_AI', 'band': 'absorbing_aerosol_index',
        'mask_bawah': 0.5,
        'vis': {'min': 0.5, 'max': 3, 'palette': ['yellow', 'orange', 'red', 'purple']},
        'skala_hitung': 5000,
        'sumber': 'Copernicus Sentinel-5P TROPOMI, Google Earth Engine',
    },
    'co': {
        'nama': 'Kolom CO (Sentinel-5P)', 'satuan': 'mol/m2',
        'col': 'COPERNICUS/S5P/OFFL/L3_CO', 'band': 'CO_column_number_density',
        'mask_bawah': 0.04,
        'vis': {'min': 0.04, 'max': 0.08, 'palette': ['yellow', 'orange', 'red', 'purple']},
        'skala_hitung': 5000,
        'sumber': 'Copernicus Sentinel-5P TROPOMI, Google Earth Engine',
    },
    'aod': {
        'nama': 'AOD 470 nm (MODIS MAIAC)', 'satuan': 'AOD',
        'col': 'MODIS/061/MCD19A2_GRANULES', 'band': 'Optical_Depth_047', 'faktor': 0.001,
        'mask_bawah': 0.3,
        'vis': {'min': 0.3, 'max': 1.5, 'palette': ['yellow', 'orange', 'red', 'purple']},
        'skala_hitung': 10000,
        'sumber': 'NASA MODIS MCD19A2 MAIAC, Google Earth Engine',
    },
    'truecolor': {
        'nama': 'True Color (MODIS Terra)', 'satuan': '',
        'col': 'MODIS/061/MOD09GA', 'band': None,
        'vis': {'bands': ['sur_refl_b01', 'sur_refl_b04', 'sur_refl_b03'],
                'min': -100, 'max': 4000, 'gamma': 1.3},
        'sumber': 'NASA MODIS MOD09GA, Google Earth Engine',
    },
}
# ===========================================================

W, S_, E, N = BOUNDS
POLA_TGL = re.compile(r'^\d{4}-\d{2}-\d{2}$')

app = Flask(__name__, static_folder=str(WEBGIS_DIR) if WEBGIS_DIR else None, static_url_path='')
CORS(app, resources={r'/api/*': {'origins': ALLOWED_ORIGINS}})

if WEBGIS_DIR:
    @app.get('/')
    def index():
        return app.send_static_file('index.html')


# ------------------------- Earth Engine -------------------------
def inisialisasi():
    if SA_EMAIL and SA_KEY:
        key_path = SA_KEY
        if SA_KEY.strip().startswith('{'):
            key_path = '/tmp/gee-key.json'
            with open(key_path, 'w') as f:
                f.write(SA_KEY)
        ee.Initialize(ee.ServiceAccountCredentials(SA_EMAIL, key_path), project=PROJECT)
    else:
        ee.Initialize(project=PROJECT)


def tanggal_episode():
    out = []
    for a, b in EPISODE:
        d, akhir = dt.date.fromisoformat(a), dt.date.fromisoformat(b)
        while d <= akhir:
            out.append(d.isoformat())
            d += dt.timedelta(days=1)
    return out


def tgl_valid(tgl):
    if not POLA_TGL.match(tgl or ''):
        return False
    try:
        dt.date.fromisoformat(tgl)
    except ValueError:
        return False
    return any(a <= tgl <= b for a, b in EPISODE)


def terapkan_kalibrasi(col, cfg):
    """Menerapkan faktor pengali dan offset (jika ada) pada koleksi citra."""
    f = cfg.get('faktor')
    off = cfg.get('offset')
    if f is not None or off is not None:
        def _hitung(img):
            res = img
            if f is not None:
                res = res.multiply(f)
            if off is not None:
                res = res.add(off)
            return res.copyProperties(img, ['system:time_start'])
        col = col.map(_hitung)
    return col


def koleksi_harian(cfg, tgl):
    d = ee.Date(tgl)
    c = ee.ImageCollection(cfg['col']).filterDate(d, d.advance(1, 'day'))
    if cfg['band']:
        c = terapkan_kalibrasi(c.select(cfg['band']), cfg)
    return c


def citra_harian(cfg, tgl, pakai_mask=True):
    """Citra rata-rata harian terpotong ke area peta; None bila hari itu tidak ada citra."""
    c = koleksi_harian(cfg, tgl)
    if c.size().getInfo() == 0:
        return None
    img = c.mean()
    if pakai_mask and cfg.get('mask_bawah') is not None:
        img = img.updateMask(img.gt(cfg['mask_bawah']))
    return img.clip(ee.Geometry.Rectangle(BOUNDS))


def kategori_pm25(nilai):
    """Kategori kualitas udara PM2.5 (ug/m3) mengacu standar ISPU/BMKG."""
    if nilai is None:
        return 'Tidak ada data'
    if nilai <= 15.5:
        return 'Baik'
    if nilai <= 55.4:
        return 'Sedang'
    if nilai <= 150.4:
        return 'Tidak Sehat'
    if nilai <= 250.4:
        return 'Sangat Tidak Sehat'
    return 'Berbahaya'


def hitung_seri(cfg):
    band, skala = cfg['band'], cfg['skala_hitung']
    luas, sumber = ee.Geometry.Rectangle(BOUNDS), ee.Geometry.Rectangle(AOI_SUMBER)
    col = terapkan_kalibrasi(ee.ImageCollection(cfg['col']).select(band), cfg)

    def hitung(tgl):
        d = ee.Date(tgl)
        c = col.filterDate(d, d.advance(1, 'day'))
        kosong = ee.Image.constant(0).updateMask(0).rename(band).toFloat()
        img = ee.Image(ee.Algorithms.If(c.size().gt(0), c.mean(), kosong))
        red = ee.Reducer.mean()
        m1 = img.reduceRegion(red, luas, skala, bestEffort=True, maxPixels=1e9).get(band)
        m2 = img.reduceRegion(red, sumber, skala, bestEffort=True, maxPixels=1e9).get(band)
        return ee.Feature(None, {'tanggal': tgl, 'luas': m1, 'sumber': m2})

    fc = ee.FeatureCollection(ee.List(tanggal_episode()).map(hitung)).getInfo()
    rows = []
    for f in fc['features']:
        p = f['properties']
        rows.append({
            'tanggal': p['tanggal'],
            'luas': None if p.get('luas') is None else round(p['luas'], 2),
            'sumber': None if p.get('sumber') is None else round(p['sumber'], 2)
        })
    return rows


# ------------------------- cache sederhana -------------------------
_cache, _lock = {}, threading.Lock()


def dari_cache(kunci, ttl, buat):
    now = time.time()
    with _lock:
        v = _cache.get(kunci)
        if v and now - v[0] < ttl:
            return v[1]
    hasil = buat()
    with _lock:
        _cache[kunci] = (time.time(), hasil)
    return hasil


# ------------------------- endpoint -------------------------
@app.get('/api/gee/layers')
def api_layers():
    return jsonify({
        'bounds': [[S_, W], [N, E]],
        'episode': EPISODE,
        'layers': {k: {'nama': c['nama'], 'satuan': c['satuan'], 'sumber': c['sumber'],
                       'min': c['vis']['min'], 'max': c['vis']['max'],
                       'palette': c['vis'].get('palette'), 'ada_seri': bool(c['band'])}
                   for k, c in LAYERS.items()},
    })


@app.get('/api/gee/tiles')
def api_tiles():
    kunci, tgl = request.args.get('layer', ''), request.args.get('tgl', '')
    cfg = LAYERS.get(kunci)
    if cfg is None:
        return jsonify(error='layer tidak dikenal'), 400
    if not tgl_valid(tgl):
        return jsonify(error='tgl harus YYYY-MM-DD dan berada di dalam episode'), 400

    def buat():
        img = citra_harian(cfg, tgl, pakai_mask=True)
        if img is None:
            return {'ada': False}
        m = img.getMapId(cfg['vis'])
        return {'ada': True, 'urlFormat': m['tile_fetcher'].url_format}

    try:
        return jsonify(dari_cache(('tile', kunci, tgl), TTL_TILE, buat))
    except ee.EEException as e:
        return jsonify(error=f'Earth Engine: {e}'), 502


@app.get('/api/gee/seri')
def api_seri():
    kunci = request.args.get('layer', '')
    cfg = LAYERS.get(kunci)
    if cfg is None or not cfg['band']:
        return jsonify(error='layer tidak dikenal atau tidak punya deret waktu'), 400
    try:
        return jsonify(dari_cache(('seri', kunci), TTL_SERI, lambda: hitung_seri(cfg)))
    except ee.EEException as e:
        return jsonify(error=f'Earth Engine: {e}'), 502


@app.get('/api/gee/nilai')
def api_nilai():
    """Mengambil nilai numerik piksel di koordinat (lat, lon) saat peta Leaflet diklik."""
    kunci = request.args.get('layer', 'pm25_cams')
    tgl = request.args.get('tgl', '')
    cfg = LAYERS.get(kunci)
    if cfg is None or not cfg['band']:
        return jsonify(error='layer tidak dikenal atau tidak punya nilai numerik'), 400
    if not tgl_valid(tgl):
        return jsonify(error='tgl harus YYYY-MM-DD dan berada di dalam episode'), 400
    try:
        lat = float(request.args.get('lat'))
        lon = float(request.args.get('lon'))
    except (TypeError, ValueError):
        return jsonify(error='parameter lat dan lon wajib berupa angka'), 400

    def ambil():
        # pakai_mask=False agar nilai rendah (<15 ug/m3) tetap terbaca saat diklik
        img = citra_harian(cfg, tgl, pakai_mask=False)
        if img is None:
            return {'ada': False, 'nilai': None}
        titik = ee.Geometry.Point([lon, lat])
        skala = cfg.get('skala_hitung', 10000)
        res = img.reduceRegion(ee.Reducer.first(), titik, skala).get(cfg['band']).getInfo()
        nilai = round(res, 2) if res is not None else None
        out = {
            'ada': nilai is not None,
            'layer': kunci,
            'nama': cfg['nama'],
            'tanggal': tgl,
            'lat': round(lat, 5),
            'lon': round(lon, 5),
            'nilai': nilai,
            'satuan': cfg['satuan'],
        }
        if kunci.startswith('pm25'):
            out['kategori'] = kategori_pm25(nilai)
        return out

    try:
        return jsonify(dari_cache(('nilai', kunci, tgl, round(lat, 3), round(lon, 3)), TTL_TILE, ambil))
    except ee.EEException as e:
        return jsonify(error=f'Earth Engine: {e}'), 502


@app.get('/api/gee/csv')
def api_csv():
    """Mengunduh data deret waktu harian dalam format CSV."""
    kunci = request.args.get('layer', 'pm25_cams')
    cfg = LAYERS.get(kunci)
    if cfg is None or not cfg['band']:
        return jsonify(error='layer tidak dikenal atau tidak punya deret waktu'), 400
    try:
        rows = dari_cache(('seri', kunci), TTL_SERI, lambda: hitung_seri(cfg))
    except ee.EEException as e:
        return jsonify(error=f'Earth Engine: {e}'), 502

    output = io.StringIO()
    writer = csv.writer(output)
    satuan = cfg['satuan']
    writer.writerow(['tanggal', f'rata_rata_area_luas ({satuan})', f'rata_rata_papua_barat ({satuan})'])
    for r in rows:
        writer.writerow([r['tanggal'], r['luas'] if r['luas'] is not None else '', r['sumber'] if r['sumber'] is not None else ''])

    return Response(
        output.getvalue(),
        mimetype='text/csv',
        headers={'Content-Disposition': f'attachment; filename=data_{kunci}_papua_barat.csv'}
    )


inisialisasi()

if __name__ == '__main__':
    app.run(host='127.0.0.1', port=5000, debug=False, threaded=True)