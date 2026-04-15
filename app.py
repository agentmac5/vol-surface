import os
import sqlite3
import requests
from flask import Flask, jsonify, request, send_file
from datetime import datetime, timedelta

# Load .env if present
_env_path = os.path.join(os.path.dirname(__file__), '.env')
if os.path.exists(_env_path):
    with open(_env_path) as _f:
        for _line in _f:
            _line = _line.strip()
            if _line and not _line.startswith('#') and '=' in _line:
                _k, _v = _line.split('=', 1)
                os.environ.setdefault(_k.strip(), _v.strip())

DB_PATH = os.path.expanduser('~/.openclaw/workspace/data/vol_surfaces.db')

# Map DELTA_FIELDS to DB column names
DELTA_TO_DB = {
    'vol95': 'd05_iv',  # vol95 = 5dp (deep OTM put, low call delta = high put delta)
    'vol90': 'd10_iv',
    'vol75': 'd25_iv',
    'vol50': 'd50_iv',
    'vol25': 'd75_iv',
    'vol10': 'd90_iv',
    'vol5':  'd95_iv',
}

app = Flask(__name__)

# Delta points mapped to /monies/implied vol fields
DELTA_FIELDS = ['vol95', 'vol90', 'vol75', 'vol50', 'vol25', 'vol10', 'vol5']
DELTA_LABELS = ['5Δp', '10Δp', '25Δp', 'ATM', '25Δc', '10Δc', '5Δc']


@app.route('/api/vol-percentile')
def vol_percentile():
    ticker = request.args.get('ticker', '').strip().upper()
    if not ticker:
        return jsonify({'error': 'Ticker is required'}), 400

    if not os.path.exists(DB_PATH):
        return jsonify({'error': 'Local vol database not found'}), 404

    # Get current surface from ORATS
    api_key = os.environ.get('ORATS_API_KEY', '810b159c-afe6-493c-ab59-bba2ad4a1fcf')
    url = f'https://api.orats.io/datav2/monies/implied?token={api_key}&ticker={ticker}'
    try:
        resp = requests.get(url, allow_redirects=True, timeout=20)
        resp.raise_for_status()
        monies = resp.json().get('data', [])
    except Exception as e:
        return jsonify({'error': f'Failed to fetch current surface: {str(e)}'}), 500

    if not monies:
        return jsonify({'error': f'No current data for {ticker}'}), 404

    trade_date = monies[0].get('tradeDate', '')
    try:
        ref_date = datetime.strptime(trade_date, '%Y-%m-%d')
    except Exception:
        ref_date = datetime.now()
    cutoff = ref_date + timedelta(days=365)

    conn = sqlite3.connect(DB_PATH)
    rows = []

    for m in sorted(monies, key=lambda x: x.get('expirDate', '')):
        expir = m.get('expirDate', '')
        if not expir:
            continue
        try:
            expir_dt = datetime.strptime(expir, '%Y-%m-%d')
        except ValueError:
            continue
        if expir_dt <= ref_date or expir_dt > cutoff:
            continue

        dte = m.get('dte', 0) or 0

        pcts = []
        for field in DELTA_FIELDS:
            db_col = DELTA_TO_DB.get(field)
            current_val = m.get(field)
            if db_col is None or current_val is None:
                pcts.append(None)
                continue

            # Try exact DTE first
            cursor = conn.execute(
                f'SELECT {db_col} FROM vol_surfaces WHERE ticker=? AND dte=? AND {db_col} IS NOT NULL',
                (ticker, dte)
            )
            hist_vals = [r[0] for r in cursor.fetchall() if r[0] is not None]

            # Fall back to ±2 day window only if exact DTE has < 20 observations
            if len(hist_vals) < 20:
                cursor = conn.execute(
                    f'SELECT {db_col} FROM vol_surfaces WHERE ticker=? AND dte BETWEEN ? AND ? AND {db_col} IS NOT NULL',
                    (ticker, dte - 2, dte + 2)
                )
                hist_vals = [r[0] for r in cursor.fetchall() if r[0] is not None]

            n = len(hist_vals)
            if n < 20:
                pcts.append(None)
                continue

            below = sum(1 for v in hist_vals if v < current_val)
            pct = round(below / n * 100, 1)
            pcts.append(pct)

        rows.append({
            'expiry': expir,
            'dte': dte,
            'percentiles': pcts
        })

    conn.close()

    if not rows:
        return jsonify({'error': 'No percentile data available'}), 404

    return jsonify({
        'ticker': ticker,
        'tradeDate': trade_date,
        'headers': DELTA_LABELS,
        'rows': rows
    })


@app.route('/api/vol-spread')
def vol_spread():
    ticker1 = request.args.get('ticker1', '').strip().upper()
    ticker2 = request.args.get('ticker2', '').strip().upper()
    base = request.args.get('base', ticker1).strip().upper()
    if not ticker1 or not ticker2:
        return jsonify({'error': 'ticker1 and ticker2 are required'}), 400

    api_key = os.environ.get('ORATS_API_KEY', '810b159c-afe6-493c-ab59-bba2ad4a1fcf')

    def fetch_surface(ticker):
        url = f'https://api.orats.io/datav2/monies/implied?token={api_key}&ticker={ticker}'
        resp = requests.get(url, allow_redirects=True, timeout=20)
        resp.raise_for_status()
        data = resp.json().get('data', [])
        today = datetime.now().date()
        # Build DTE -> row map, calculating DTE from expirDate if not provided
        by_dte = {}
        for m in data:
            dte = m.get('dte')
            if dte is None:
                expir = m.get('expirDate', '')
                try:
                    dte = (datetime.strptime(expir, '%Y-%m-%d').date() - today).days
                    m['dte'] = dte
                except Exception:
                    continue
            if dte is not None and dte > 0:
                by_dte[dte] = m
        return by_dte, data

    try:
        surface1, raw1 = fetch_surface(ticker1)
        surface2, raw2 = fetch_surface(ticker2)
    except Exception as e:
        return jsonify({'error': f'Failed to fetch surfaces: {str(e)}'}), 500

    if not surface1 or not surface2:
        return jsonify({'error': 'No data for one or both tickers'}), 404

    trade_date = raw1[0].get('tradeDate', '') if raw1 else ''
    try:
        ref_date = datetime.strptime(trade_date, '%Y-%m-%d')
    except Exception:
        ref_date = datetime.now()
    cutoff = ref_date + timedelta(days=365)

    # Find common DTEs
    common_dtes = sorted(set(surface1.keys()) & set(surface2.keys()))
    common_dtes = [d for d in common_dtes if d >= 1]

    # Filter to within 1 year
    def expir_ok(m):
        expir = m.get('expirDate', '')
        try:
            return ref_date < datetime.strptime(expir, '%Y-%m-%d') <= cutoff
        except Exception:
            return False

    common_dtes = [d for d in common_dtes if expir_ok(surface1[d])]

    if not common_dtes:
        return jsonify({'error': 'No common DTE expirations found'}), 404

    # Build spread rows + percentiles from DB
    conn = sqlite3.connect(DB_PATH) if os.path.exists(DB_PATH) else None
    rows = []

    for dte in common_dtes:
        m1 = surface1[dte]
        m2 = surface2[dte]
        expir = m1.get('expirDate', '')

        spread_vols = []
        spread_pcts = []

        for field in DELTA_FIELDS:
            v1 = m1.get(field)
            v2 = m2.get(field)
            if v1 is None or v2 is None:
                spread_vols.append(None)
                spread_pcts.append(None)
                continue

            # Spread: ticker2 - base (or ticker2 - ticker1)
            base_val = m1.get(field) if base == ticker1 else m2.get(field)
            other_val = m2.get(field) if base == ticker1 else m1.get(field)
            spread = round((other_val - base_val) * 100, 2)
            spread_vols.append(spread)

            # Spread percentile from DB
            if conn:
                db_col = DELTA_TO_DB.get(field)
                if db_col:
                    base_ticker = ticker1 if base == ticker1 else ticker2
                    other_ticker = ticker2 if base == ticker1 else ticker1

                    cur = conn.execute(
                        f'SELECT a.trade_date, a.{db_col}, b.{db_col} FROM vol_surfaces a '
                        f'JOIN vol_surfaces b ON a.trade_date=b.trade_date AND a.dte=b.dte '
                        f'WHERE a.ticker=? AND b.ticker=? AND a.dte=? '
                        f'AND a.{db_col} IS NOT NULL AND b.{db_col} IS NOT NULL',
                        (other_ticker, base_ticker, dte)
                    )
                    hist_pairs = cur.fetchall()

                    if len(hist_pairs) < 20:
                        cur = conn.execute(
                            f'SELECT a.trade_date, a.{db_col}, b.{db_col} FROM vol_surfaces a '
                            f'JOIN vol_surfaces b ON a.trade_date=b.trade_date AND a.dte=b.dte '
                            f'WHERE a.ticker=? AND b.ticker=? AND a.dte BETWEEN ? AND ? '
                            f'AND a.{db_col} IS NOT NULL AND b.{db_col} IS NOT NULL',
                            (other_ticker, base_ticker, dte - 2, dte + 2)
                        )
                        hist_pairs = cur.fetchall()

                    if len(hist_pairs) >= 20:
                        hist_spreads = [r[1] - r[2] for r in hist_pairs]
                        below = sum(1 for s in hist_spreads if s < (other_val - base_val))
                        spread_pcts.append(round(below / len(hist_spreads) * 100, 1))
                    else:
                        spread_pcts.append(None)
                else:
                    spread_pcts.append(None)
            else:
                spread_pcts.append(None)

        # RR and BF for each ticker
        def get_rr_bf(m_data):
            v25 = m_data.get('vol25', 0) or 0
            v50 = m_data.get('vol50', 0) or 0
            v75 = m_data.get('vol75', 0) or 0
            rr = round((v75 - v25) * 100, 2)
            bf = round(((v75 + v25) / 2 - v50) * 100, 2)
            return rr, bf

        rr1, bf1 = get_rr_bf(m1)
        rr2, bf2 = get_rr_bf(m2)
        base_rr = rr1 if base == ticker1 else rr2
        other_rr = rr2 if base == ticker1 else rr1
        base_bf = bf1 if base == ticker1 else bf2
        other_bf = bf2 if base == ticker1 else bf1
        spread_rr = round(other_rr - base_rr, 2)
        spread_bf = round(other_bf - base_bf, 2)

        # Percentile of spread RR and BF
        def get_spread_stat_pct(col_put, col_call, col_atm, ticker_a, ticker_b, stat):
            """stat: 'rr' or 'bf'"""
            if conn is None:
                return None
            if stat == 'rr':
                cur = conn.execute(
                    'SELECT a.d25_iv, a.d75_iv, b.d25_iv, b.d75_iv FROM vol_surfaces a '
                    'JOIN vol_surfaces b ON a.trade_date=b.trade_date AND a.dte=b.dte '
                    'WHERE a.ticker=? AND b.ticker=? AND a.dte=?',
                    (ticker_a, ticker_b, dte)
                )
                pairs = cur.fetchall()
                if len(pairs) < 20:
                    cur = conn.execute(
                        'SELECT a.d25_iv, a.d75_iv, b.d25_iv, b.d75_iv FROM vol_surfaces a '
                        'JOIN vol_surfaces b ON a.trade_date=b.trade_date AND a.dte=b.dte '
                        'WHERE a.ticker=? AND b.ticker=? AND a.dte BETWEEN ? AND ?',
                        (ticker_a, ticker_b, dte - 2, dte + 2)
                    )
                    pairs = cur.fetchall()
                if len(pairs) < 20:
                    return None
                # RR = (d25_iv - d75_iv) for each ticker (25d put - 25d call)
                hist = [(r[0] - r[1]) - (r[2] - r[3]) for r in pairs]
                current = (spread_rr / 100)
            else:  # bf
                cur = conn.execute(
                    'SELECT a.d25_iv, a.d75_iv, a.d50_iv, b.d25_iv, b.d75_iv, b.d50_iv FROM vol_surfaces a '
                    'JOIN vol_surfaces b ON a.trade_date=b.trade_date AND a.dte=b.dte '
                    'WHERE a.ticker=? AND b.ticker=? AND a.dte=?',
                    (ticker_a, ticker_b, dte)
                )
                pairs = cur.fetchall()
                if len(pairs) < 20:
                    cur = conn.execute(
                        'SELECT a.d25_iv, a.d75_iv, a.d50_iv, b.d25_iv, b.d75_iv, b.d50_iv FROM vol_surfaces a '
                        'JOIN vol_surfaces b ON a.trade_date=b.trade_date AND a.dte=b.dte '
                        'WHERE a.ticker=? AND b.ticker=? AND a.dte BETWEEN ? AND ?',
                        (ticker_a, ticker_b, dte - 2, dte + 2)
                    )
                    pairs = cur.fetchall()
                if len(pairs) < 20:
                    return None
                hist_a = [(r[0] + r[1]) / 2 - r[2] for r in pairs]
                hist_b = [(r[3] + r[4]) / 2 - r[5] for r in pairs]
                hist = [a - b for a, b in zip(hist_a, hist_b)]
                current = spread_bf / 100

            below = sum(1 for v in hist if v < current)
            return round(below / len(hist) * 100, 1)

        other_ticker = ticker2 if base == ticker1 else ticker1
        base_ticker_name = ticker1 if base == ticker1 else ticker2
        rr_spread_pct = get_spread_stat_pct('d25_iv', 'd75_iv', 'd50_iv', other_ticker, base_ticker_name, 'rr')
        bf_spread_pct = get_spread_stat_pct('d25_iv', 'd75_iv', 'd50_iv', other_ticker, base_ticker_name, 'bf')

        rows.append({
            'expiry': expir,
            'dte': dte,
            'spread_vols': spread_vols,
            'spread_pcts': spread_pcts,
            'spread_rr': spread_rr,
            'rr_spread_pct': rr_spread_pct,
            'spread_bf': spread_bf,
            'bf_spread_pct': bf_spread_pct
        })

    if conn:
        conn.close()

    return jsonify({
        'ticker1': ticker1,
        'ticker2': ticker2,
        'base': base,
        'tradeDate': trade_date,
        'headers': DELTA_LABELS,
        'rows': rows
    })


@app.route('/api/vol-greeks')
def vol_greeks():
    """Returns ATM vol, 25d RR, 25d BF per expiration with 2yr percentiles."""
    ticker = request.args.get('ticker', '').strip().upper()
    if not ticker:
        return jsonify({'error': 'Ticker is required'}), 400

    api_key = os.environ.get('ORATS_API_KEY', '810b159c-afe6-493c-ab59-bba2ad4a1fcf')
    url = f'https://api.orats.io/datav2/monies/implied?token={api_key}&ticker={ticker}'
    try:
        resp = requests.get(url, allow_redirects=True, timeout=20)
        resp.raise_for_status()
        monies = resp.json().get('data', [])
    except Exception as e:
        return jsonify({'error': f'Failed to fetch data: {str(e)}'}), 500

    if not monies:
        return jsonify({'error': f'No data for {ticker}'}), 404

    trade_date = monies[0].get('tradeDate', '')
    try:
        ref_date = datetime.strptime(trade_date, '%Y-%m-%d')
    except Exception:
        ref_date = datetime.now()
    cutoff = ref_date + timedelta(days=365)

    conn = sqlite3.connect(DB_PATH) if os.path.exists(DB_PATH) else None
    rows = []

    for m in sorted(monies, key=lambda x: x.get('expirDate', '')):
        expir = m.get('expirDate', '')
        if not expir:
            continue
        try:
            expir_dt = datetime.strptime(expir, '%Y-%m-%d')
        except ValueError:
            continue
        if expir_dt <= ref_date or expir_dt > cutoff:
            continue

        dte = m.get('dte')
        if dte is None:
            try:
                dte = (expir_dt.date() - ref_date.date()).days
            except Exception:
                continue

        v25 = m.get('vol25', 0) or 0
        v50 = m.get('vol50', 0) or 0
        v75 = m.get('vol75', 0) or 0
        atm  = round(v50 * 100, 2)
        rr25 = round((v75 - v25) * 100, 2)
        bf25 = round(((v75 + v25) / 2 - v50) * 100, 2)

        def get_pct(col, current_val):
            if conn is None or current_val is None:
                return None
            cur = conn.execute(
                f'SELECT {col} FROM vol_surfaces WHERE ticker=? AND dte=? AND {col} IS NOT NULL',
                (ticker, dte)
            )
            vals = [r[0] for r in cur.fetchall() if r[0] is not None]
            if len(vals) < 20:
                cur = conn.execute(
                    f'SELECT {col} FROM vol_surfaces WHERE ticker=? AND dte BETWEEN ? AND ? AND {col} IS NOT NULL',
                    (ticker, dte - 2, dte + 2)
                )
                vals = [r[0] for r in cur.fetchall() if r[0] is not None]
            if len(vals) < 20:
                return None
            below = sum(1 for v in vals if v < current_val)
            return round(below / len(vals) * 100, 1)

        def get_spread_pct(col_a, col_b, current_spread):
            """Percentile of (col_a - col_b) spread vs history."""
            if conn is None:
                return None
            cur = conn.execute(
                f'SELECT {col_a}, {col_b} FROM vol_surfaces WHERE ticker=? AND dte=? AND {col_a} IS NOT NULL AND {col_b} IS NOT NULL',
                (ticker, dte)
            )
            pairs = cur.fetchall()
            if len(pairs) < 20:
                cur = conn.execute(
                    f'SELECT {col_a}, {col_b} FROM vol_surfaces WHERE ticker=? AND dte BETWEEN ? AND ? AND {col_a} IS NOT NULL AND {col_b} IS NOT NULL',
                    (ticker, dte - 2, dte + 2)
                )
                pairs = cur.fetchall()
            if len(pairs) < 20:
                return None
            hist = [r[0] - r[1] for r in pairs]
            below = sum(1 for v in hist if v < current_spread / 100)
            return round(below / len(hist) * 100, 1)

        def get_bf_pct(col_put, col_call, col_atm, current_bf):
            if conn is None:
                return None
            cur = conn.execute(
                f'SELECT {col_put}, {col_call}, {col_atm} FROM vol_surfaces WHERE ticker=? AND dte=? AND {col_put} IS NOT NULL AND {col_call} IS NOT NULL AND {col_atm} IS NOT NULL',
                (ticker, dte)
            )
            trips = cur.fetchall()
            if len(trips) < 20:
                cur = conn.execute(
                    f'SELECT {col_put}, {col_call}, {col_atm} FROM vol_surfaces WHERE ticker=? AND dte BETWEEN ? AND ? AND {col_put} IS NOT NULL AND {col_call} IS NOT NULL AND {col_atm} IS NOT NULL',
                    (ticker, dte - 2, dte + 2)
                )
                trips = cur.fetchall()
            if len(trips) < 20:
                return None
            hist = [(r[0] + r[1]) / 2 - r[2] for r in trips]
            below = sum(1 for v in hist if v < current_bf / 100)
            return round(below / len(hist) * 100, 1)

        atm_pct  = get_pct('d50_iv', v50)
        rr_pct   = get_spread_pct('d25_iv', 'd75_iv', rr25)  # d25_iv=25Δput, d75_iv=25Δcall
        bf_pct   = get_bf_pct('d25_iv', 'd75_iv', 'd50_iv', bf25)

        rows.append({
            'expiry': expir,
            'dte': dte,
            'atm': atm,   'atm_pct': atm_pct,
            'rr25': rr25, 'rr_pct': rr_pct,
            'bf25': bf25, 'bf_pct': bf_pct,
        })

    if conn:
        conn.close()

    if not rows:
        return jsonify({'error': 'No data'}), 404

    return jsonify({'ticker': ticker, 'tradeDate': trade_date, 'rows': rows})


@app.route('/api/vol-history')
def vol_history():
    ticker = request.args.get('ticker', '').strip().upper()
    dte = request.args.get('dte', type=int)
    delta = request.args.get('delta', '').strip()  # e.g. 'vol75', 'd25_iv'
    if not ticker or dte is None or not delta:
        return jsonify({'error': 'ticker, dte, delta required'}), 400
    if not os.path.exists(DB_PATH):
        return jsonify({'error': 'Database not found'}), 404

    # Accept either monies field name (vol75) or db col name (d25_iv)
    db_col = DELTA_TO_DB.get(delta, delta)
    # Validate column name against known columns
    valid_cols = set(DELTA_TO_DB.values())
    if db_col not in valid_cols:
        return jsonify({'error': f'Unknown delta: {delta}'}), 400

    conn = sqlite3.connect(DB_PATH)
    # Exact DTE first, fall back to ±2
    cur = conn.execute(
        f'SELECT trade_date, {db_col} FROM vol_surfaces '
        f'WHERE ticker=? AND dte=? AND {db_col} IS NOT NULL ORDER BY trade_date',
        (ticker, dte)
    )
    rows = cur.fetchall()
    if len(rows) < 20:
        cur = conn.execute(
            f'SELECT trade_date, {db_col} FROM vol_surfaces '
            f'WHERE ticker=? AND dte BETWEEN ? AND ? AND {db_col} IS NOT NULL ORDER BY trade_date',
            (ticker, dte - 2, dte + 2)
        )
        rows = cur.fetchall()
    conn.close()

    if not rows:
        return jsonify({'error': 'No historical data for this DTE/delta'}), 404

    dates = [r[0] for r in rows]
    vals  = [round(r[1] * 100, 2) for r in rows]

    sorted_vals = sorted(vals)
    n = len(sorted_vals)
    q1 = sorted_vals[int(n * 0.25)]
    q3 = sorted_vals[int(n * 0.75)]
    iqr = q3 - q1
    lo = q1 - 3.0 * iqr
    hi = q3 + 3.0 * iqr

    # Filter outliers from display series (keep dates aligned)
    filtered = [(d, v) for d, v in zip(dates, vals) if lo <= v <= hi]
    clean_dates = [r[0] for r in filtered]
    clean_vals  = [r[1] for r in filtered]

    # Percentiles from cleaned series
    sv = sorted(clean_vals)
    nc = len(sv)
    p25 = sv[int(nc * 0.25)] if nc else q1
    p50 = sv[int(nc * 0.50)] if nc else sorted_vals[int(n * 0.50)]
    p75 = sv[int(nc * 0.75)] if nc else q3

    return jsonify({
        'ticker': ticker, 'dte': dte, 'delta': delta,
        'dates': clean_dates, 'vals': clean_vals,
        'p25': round(p25, 2), 'p50': round(p50, 2), 'p75': round(p75, 2),
        'count': nc
    })


@app.route('/')
def index():
    return send_file('index.html')


@app.route('/api/vol-surface')
def vol_surface():
    ticker = request.args.get('ticker', '').strip().upper()
    if not ticker:
        return jsonify({'error': 'Ticker is required'}), 400

    api_key = os.environ.get('ORATS_API_KEY', '810b159c-afe6-493c-ab59-bba2ad4a1fcf')

    url = f'https://api.orats.io/datav2/monies/implied?token={api_key}&ticker={ticker}'

    try:
        resp = requests.get(url, allow_redirects=True, timeout=20)
        resp.raise_for_status()
        payload = resp.json()
    except requests.exceptions.Timeout:
        return jsonify({'error': 'Request to ORATS timed out'}), 504
    except requests.exceptions.HTTPError as e:
        return jsonify({'error': f'ORATS API error: {e.response.status_code}'}), 502
    except Exception as e:
        return jsonify({'error': f'Failed to fetch data: {str(e)}'}), 500

    monies = payload.get('data', [])
    if not monies:
        return jsonify({'error': f'No data returned for {ticker}'}), 404

    spot_price = monies[0].get('stockPrice')
    trade_date = monies[0].get('tradeDate')

    # Filter to expiries within 1 year
    try:
        ref_date = datetime.strptime(trade_date, '%Y-%m-%d') if trade_date else datetime.now()
    except Exception:
        ref_date = datetime.now()
    cutoff = ref_date + timedelta(days=365)

    rows = []
    for m in sorted(monies, key=lambda x: x.get('expirDate', '')):
        expir = m.get('expirDate', '')
        if not expir:
            continue
        try:
            expir_dt = datetime.strptime(expir, '%Y-%m-%d')
        except ValueError:
            continue
        if expir_dt <= ref_date or expir_dt > cutoff:
            continue

        vols = [round(m.get(f, 0) * 100, 2) for f in DELTA_FIELDS]
        confidence = m.get('confidence')
        confidence_pct = round(confidence * 100, 1) if confidence is not None else None
        # Calculate DTE from expirDate if not provided
        dte = m.get('dte')
        if dte is None:
            try:
                dte = (datetime.strptime(expir, '%Y-%m-%d').date() - ref_date.date()).days
            except Exception:
                dte = ''

        # 25d RR and BF
        v25 = m.get('vol25', 0) or 0
        v50 = m.get('vol50', 0) or 0
        v75 = m.get('vol75', 0) or 0
        rr25 = round((v75 - v25) * 100, 2)
        bf25 = round(((v75 + v25) / 2 - v50) * 100, 2)

        rows.append({
            'expiry': expir,
            'dte': dte,
            'vols': vols,
            'confidence': confidence_pct,
            'rr25': rr25,
            'bf25': bf25
        })

    if not rows:
        return jsonify({'error': f'Could not build vol surface for {ticker}'}), 404

    return jsonify({
        'ticker': ticker,
        'spot': spot_price,
        'tradeDate': trade_date,
        'headers': DELTA_LABELS,
        'rows': rows
    })


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5050, debug=False)
