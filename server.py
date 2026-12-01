from functools import lru_cache
from gzip import compress
import requests
import secrets
import json
from hashlib import sha256
import prediction_team
import prediction_audit
import market_math
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import today
import player_history
import history_loader
import pick_results
import psycopg
from player_photos import attach_photos
from membership import trial_daily_board, account, daily_trial_picks, init_accounts, premium_required, owner_required, check_csrf, database, private_paid_test, broadcast_entitlement
from flask import Flask, g, request, jsonify, send_from_directory, redirect, render_template, session
import pandas as pd
import numpy as np
from io import StringIO
from engine import predict,evaluate,backtest,wilson_interval
from pathlib import Path
from sportsdata import test_connection
from owner_dashboard import init_owner
ROOT=Path(__file__).parent
app=Flask(__name__, static_folder=None)
init_accounts(app)
init_owner(app)
prediction_audit.init_audit(app)

# Start best-effort endpoint checks; alerts require Telegram secrets in Render.
from pikbot_monitor import start_monitor
start_monitor()





@app.get('/<asset>')
def public_asset(asset):
    if asset == 'livecast-three.js':
        return send_from_directory(ROOT/'static'/'vendor', 'three-livecast.js', mimetype='text/javascript')
    if asset not in {
        'sw.js', 'manifest.webmanifest', 'icon-192.png', 'icon-512.png', 'apple-touch-icon.png',
        'splash.png', 'icon.svg', 'owner.webmanifest', 'owner-icon-192.png', 'owner-icon-512.png',
        'livecast-hoopers.webp', 'livecast-roster.webp', 'livecast-3d.js', 'livecast-arena.webp',
        'livecast-face-uv.webp', 'livecast-field.js',
        'livecast-photo-football.webp', 'livecast-photo-baseball.webp',
        'livecast-photo-hockey.webp', 'livecast-photo-mma.webp', 'livecast-photo-wnba.webp',
    }:
        return jsonify(error='Not found'), 404
    return send_from_directory(ROOT/'static', asset)

@app.after_request
def prevent_private_caching(response):
    if request.path in ('/', '/owner', '/watch') or request.path.startswith(('/api/', '/login', '/owner/', '/billing/', '/logout')):
        response.headers['Cache-Control'] = 'no-store, private'
    if (request.endpoint == 'todays_predictions' and request.method == 'GET'
            and response.status_code == 200 and response.is_json):
        response.vary.add('Accept-Encoding')
        if request.accept_encodings.quality('gzip') > 0 and (response.content_length or 0) > 4096:
            response.set_data(compress(response.get_data(), compresslevel=3, mtime=0))
            response.headers['Content-Encoding'] = 'gzip'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'DENY'
    response.headers['Referrer-Policy'] = 'no-referrer'
    response.headers['Strict-Transport-Security'] = 'max-age=31536000'
    response.headers['Permissions-Policy'] = 'camera=(), microphone=(), geolocation=(), payment=()'
    nonce = secrets.token_urlsafe(24)
    if response.mimetype == 'text/html' and response.status_code == 200:
        response.direct_passthrough = False
        response.set_data(response.get_data(as_text=True).replace('<script>', '<script nonce="' + nonce + '">'))
        response.headers.pop('ETag', None)
    response.headers['Content-Security-Policy'] = (
        "default-src 'self'; script-src 'self' 'nonce-" + nonce + "'; "
        "style-src 'self' 'unsafe-inline'; img-src 'self' https: data:; "
        "connect-src 'self'; worker-src 'self'; object-src 'none'; "
        "base-uri 'none'; frame-ancestors 'none'; "
        "form-action 'self' https://checkout.stripe.com https://billing.stripe.com"
    )
    return response

def parse_csv(upload,required):
    if not upload or not upload.filename.lower().endswith('.csv'):raise ValueError('Upload a .csv file')
    if request.content_length and request.content_length>4_000_000:raise ValueError('Upload too large (4 MB maximum)')
    df=pd.read_csv(StringIO(upload.read().decode('utf-8-sig')),low_memory=False)
    missing=set(required)-set(df.columns)
    if missing:raise ValueError('Missing columns: '+', '.join(sorted(missing)))
    if len(df)>25000:raise ValueError('Maximum 25,000 rows per file')
    return df

def records(df):
    if df.empty:return []
    return df.replace({np.nan:None}).to_dict(orient='records')


def read_history_cache(key):
    try:
        with database() as conn:
            row = conn.execute('SELECT payload FROM pikbot_history_cache WHERE cache_key=%s AND expires>NOW()', (key,)).fetchone()
        return history_loader.decode(row['payload']) if row else None
    except (psycopg.Error, ValueError, KeyError):
        app.logger.warning('History cache read unavailable')
        return None


def write_history_cache(key, frame):
    try:
        payload = history_loader.encode(frame)
        with database() as conn:
            conn.execute('DELETE FROM pikbot_history_cache WHERE expires<=NOW()')
            conn.execute('''INSERT INTO pikbot_history_cache VALUES (%s,%s::jsonb,NOW()+INTERVAL '6 hours')
                ON CONFLICT (cache_key) DO UPDATE SET payload=EXCLUDED.payload,expires=EXCLUDED.expires''', (key, payload))
    except (psycopg.Error, ValueError, TypeError):
        app.logger.warning('History cache write unavailable')

@app.get('/')
def index():
    record = account()
    if not record:
        return redirect('/login')
    if private_paid_test(record) and request.args.get('view') != 'picks':
        return redirect('/owner')
    return send_from_directory(ROOT/'static','index.html')

@app.get('/owner/picks')
def owner_picks():
    record = account()
    if not record or not private_paid_test(record):
        return redirect('/owner/login')
    return send_from_directory(ROOT/'static', 'index.html')


@app.post('/api/analyze')
@owner_required
def analyze_endpoint():
    check_csrf()
    run_backtest = request.form.get('backtest') == 'true'
    try:
        h=parse_csv(request.files.get('history'),['sport','player','stat','date','value'])
        o=parse_csv(request.files.get('offers'),['sport','player','stat','line','as_of','offer_id','event_id'])
        return analyze(h, o, run_backtest)
    except (ValueError,UnicodeError,pd.errors.ParserError) as e:return jsonify(error=str(e)),400

def analyze(h,o,run_backtest, *, trial_live=False, live=False):
    try:
        # Live quality gate v2: require a meaningful recent sample rather than
        # publishing low-history estimates. Uploaded historical research retains
        # the original baseline for apples-to-apples comparison.
        pred=predict(h,o,min_games=20 if live else 12,
                     max_age_days=14 if live else 30,include_history=live)
        if trial_live and not pred.empty:
            pred = daily_trial_picks(pred)
            if pred.empty:
                return jsonify(error='Your three live picks for today have been used. The limit resets at midnight Eastern.'), 429
        entries=pd.DataFrame() if live else evaluate(pred,min_prob=.75,max_entries=10)
        picks = pred.sort_values('p_raw', ascending=False) if not pred.empty else pred
        if live and not picks.empty:
            picks = picks.drop_duplicates(['sport', 'event_id', 'player', 'stat', 'line'])
        if not live or trial_live:
            picks = picks.head(60)
        result={'disclaimer':'Statistical estimates are uncalibrated and not guaranteed. Uploaded offers are not verified live lines.',
                'picks':records(picks[['sport','player','stat','line','side','p_raw','projection','games'] + (['event_id', 'p_push', 'recent_games', 'playing_time'] if live else [])] if not picks.empty else picks),
                'entries':records(entries[['Pick 1','Pick 2','Estimated all-hit %','Pick 1 %','Pick 2 %']] if not entries.empty else entries),
                'count':len(pred) if trial_live else len(pred)//2,'backtest':None}
        if run_backtest:
            if 'actual' not in o.columns:raise ValueError('Backtest needs an actual column in offers.csv')
            p,e=backtest(h,o)
            wins=int(e.entry_win.sum()) if not e.empty else 0
            lo,hi=wilson_interval(wins,len(e))
            result['backtest']={'entries':len(e),'wins':wins,'win_rate':round(100*wins/len(e),2) if len(e) else None,'interval':[round(lo*100,2),round(hi*100,2)] if len(e) else None,'individual_picks':len(p),'brier':round(float(p.brier.mean()),4) if len(p) else None,'note':'Research-only; overlapping picks may invalidate independence-based confidence intervals.'}
        return jsonify(result)
    except (ValueError,KeyError,TypeError) as e:return jsonify(error=str(e)),400

@app.get('/about-pikbot')
def about_pikbot_page():
    """Standalone, accessible About page independent of dashboard JavaScript."""
    from flask import Response
    page = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>About PikBot</title><style>body{font-family:system-ui;background:#07140d;color:#e5f7e9;margin:0;padding:24px;line-height:1.6}main{max-width:740px;margin:auto}a{color:#a7ff7b}section{background:#12241a;padding:22px;border-radius:16px;margin:18px 0}h1,h2{color:#b3ff84}</style></head><body><main><a href="/">← Back to PikBot</a><h1>About PikBot</h1><section><h2>What is PikBot?</h2><p>PikBot is a sports research and pick-analysis platform. It helps users explore player statistics, matchups, player-prop lines, and data-driven MORE/LESS research selections across supported sports and platforms.</p><p>Members can use Hot and Cold historical pick labels and the Auto Pick tool to assemble a research ticket when reviewed selections are available. Plus and Owner dashboards have additional features.</p></section><section><h2>Important disclaimer</h2><p>PikBot is for information, education, and entertainment only. No pick, ticket, win rate, probability, or trend guarantees a win or profit. Data and lines may be delayed, inaccurate, or unavailable. Historical results do not predict future performance. PikBot does not place bets or act as a sportsbook, and does not provide financial advice.</p><p>Betting involves risk of financial loss. Check platform lines independently, follow applicable laws and age restrictions, and never wager money you cannot afford to lose. Seek local support if gambling becomes a problem.</p></section><a href="/">Return to PikBot</a></main></body></html>"""
    return Response(page, mimetype='text/html')


@app.get('/api/today')
@premium_required
def todays_sports():
    browse = request.args.get('upcoming') == '1' and g.membership_access == 'subscriber'
    now = datetime.now(timezone.utc)
    sports = list(today.SPORTS)
    if not browse:
        try:
            sports = today.active_sports(today.bucket(30))
        except today.FeedError as exc:
            app.logger.warning('Sports catalog unavailable: %s', exc)
    def load_slate(sport):
        try:
            return sport, (today.browse_events if browse else today.today_events)(sport, now)
        except today.FeedError as exc:
            app.logger.warning('Schedule unavailable for %s: %s', sport, exc)
            return sport, []
    with ThreadPoolExecutor(max_workers=7) as pool:
        slates = list(pool.map(load_slate, sports))
    return jsonify(sports=[{
        'name': sport, 'events': len(games),
        'matchups': [{'id': game['id'], 'home': game.get('home_team'), 'away': game.get('away_team'),
                      'starts_at': game.get('commence_time'),
                      'started': today.timestamp(game['commence_time']) <= now}
                     for game in sorted(games, key=lambda game: game['commence_time'])],
    } for sport, games in slates if games or browse])

@app.get('/api/kalshi/markets')
@premium_required
def kalshi_markets():
    series = request.args.get('series', today.KALSHI_SERIES[0])
    if series not in today.KALSHI_SERIES:
        return jsonify(error='Choose a supported Kalshi market.'), 400
    try:
        return jsonify(markets=today.kalshi_markets(series, today.bucket(1)))
    except today.FeedError as exc:
        return jsonify(error=str(exc)), 503


@app.get('/api/today/predictions')
@premium_required
def todays_predictions(_sport=None, _bookmaker=None):
    if g.membership_access == 'trial':
        board = trial_daily_board()
        if board:
            return jsonify(error='Today’s saved trial selections were issued by the earlier unvalidated model. No team-approved replacements are available.'), 404
    sport = _sport if _sport is not None else request.args.get('sport', '')
    if sport not in today.SPORTS:
        return jsonify(error='Choose a supported sport.'), 400
    bookmaker = (today.DEFAULT_BOOK if g.membership_access == 'trial'
                 else (_bookmaker if _bookmaker is not None else request.args.get('bookmaker', today.DEFAULT_BOOK)))
    if bookmaker not in today.BOOKMAKERS:
        return jsonify(error='Choose a supported line source.'), 400
    book_label = today.BOOKMAKERS[bookmaker]
    browse = request.args.get('upcoming') == '1' and g.membership_access == 'subscriber'
    directory = os.getenv('PIKBOT_LIVE_HISTORY_DIR')
    key, _ = today.SPORTS[sport]
    path = Path(directory) / (key + '.csv') if directory else None
    try:
        now = datetime.now(timezone.utc)
        available = today.offers(sport, now, event_id=request.args.get('event_id'), bookmaker=bookmaker,
                                 expanded=g.membership_access != 'trial',
                                 **({'browse': True} if browse else {}))
        if not available:
            return jsonify(error=f'No fresh {book_label} lines are available for the covered game.'), 404
        offers = pd.DataFrame(available)
        history = (pd.read_csv(path) if path and path.is_file()
                   else history_loader.load(sport, offers, now, player_history.load_history,
                                            read_history_cache, write_history_cache))
        if not set(player_history.COLUMNS).issubset(history.columns):
            return jsonify(error='The player history has invalid columns.'), 503
    except history_loader.HistoryPending as exc:
        return jsonify(error=str(exc), code='history_pending'), 503, {'Retry-After': '3'}
    except today.FeedError as exc:
        app.logger.error('Player picks provider failure: sport=%s bookmaker=%s reason=%s', sport, bookmaker, str(exc))
        return jsonify(error=str(exc)), 503
    except (OSError, ValueError, KeyError) as exc:
        app.logger.exception('Player picks history failure: sport=%s bookmaker=%s', sport, bookmaker)
        return jsonify(error='Recent player stats could not be read.'), 503
    if offers.empty:
        return jsonify(error='No current lines match the available player stats.'), 404
    # Review the complete board before spending trial allowance or publishing selections.
    response = app.make_response(analyze(history, offers, False, live=True))
    if response.status_code != 200:
        return response
    result = response.get_json(silent=True)
    if not result or not result.get('picks'):
        return jsonify(error='There is not enough matching recent player history.'), 404
    stats_source = {'NBA': 'BALLDONTLIE', 'NFL': 'nflverse', 'COLLEGE FOOTBALL': 'CollegeFootballData', 'COLLEGE BASKETBALL': 'CollegeBasketballData'}.get(sport, '') if not (path and path.is_file()) else ''
    if not (path and path.is_file()) and sport in player_history.DUNK_LEAGUES and (os.getenv('DUNKAPI_API_KEY') or os.getenv('DUNKAPI_KEY')):
        stats_source = 'DunkAPI'
    if not (path and path.is_file()) and sport in player_history.ADDITIONAL_FEEDS:
        stats_source = player_history.ADDITIONAL_FEEDS[sport][0]
    stats_source = history.attrs.get('source', stats_source)
    if 'reserve' not in stats_source and g.membership_access != 'trial':
        attach_photos(result['picks'])
    for pick in result['picks']:
        if not pick.get('photo_url'):
            pick['photo_url'] = history.attrs.get('photos', {}).get(pick['player'])
    matchups = {game['id']: game for game in (today.browse_events if browse else today.today_events)(sport, now)}
    history_digest = sha256(history.to_csv(index=False).encode()).hexdigest()
    benchmarks = today.benchmark_lines(sport,result['picks'][0]['event_id'],now,
                                      expanded=g.membership_access != 'trial')
    offers_by_line = {}
    for offer in available:
        offers_by_line.setdefault((offer['event_id'], offer['player'], offer['stat'], offer['line']), offer)
    for pick in result['picks']:
        game = matchups.get(pick['event_id'], {})
        pick['matchup'] = ' at '.join(filter(None, (game.get('away_team'), game.get('home_team'))))
        pick['starts_at'] = game.get('commence_time')
        pick['bookmaker'] = book_label
        offer = offers_by_line.get((pick['event_id'], pick['player'], pick['stat'], pick['line']), {})
        pick['line_updated_at'] = offer.get('line_updated_at')
        pick['stats_source'] = stats_source
        pick['history_digest'] = history_digest
        pick['team_review'] = prediction_team.review(pick, offer, now)
        pick['market_review'] = market_math.comparison(pick,offer,
            benchmarks.get((pick['player'],pick['stat'],pick['line']),{}),now)
        pick['reason'] = pick_reason(pick)
    result['entries'] = []  # Unvalidated independence-based entries are research, not recommendations.
    result['team_version'] = prediction_team.MODEL_VERSION
    result['approved_count'] = sum(p['team_review']['approved'] for p in result['picks'])
    if bookmaker == today.DEFAULT_BOOK:
        oldest = min((updated for pick in result['picks']
                      if (updated := today.timestamp(pick.get('line_updated_at')))), default=None)
        if oldest:
            expires = oldest + today.PRIZEPICKS_MAX_LINE_AGE
            if expires <= datetime.now(timezone.utc):
                return jsonify(error='The PrizePicks feed needs a fresh update. Refresh the lines to check again.'), 404
            result['line_expires_at'] = expires.isoformat()
    try:
        prediction_audit.archive(result['picks'], datetime.now(timezone.utc))
    except (psycopg.Error, ValueError):
        return jsonify(error='Predictions could not be recorded before game time. Please refresh the matchup.'), 503
    result['source'] = book_label + (' · Stats: ' + stats_source if stats_source else '')
    result['disclaimer'] = f'Research projections for {book_label} lines. Team review is active; no picks are approved as validated recommendations. Raw scores are not verified win probabilities.'
    if 'SportsDataverse' in stats_source:
        result['disclaimer'] += ' Reserve stats: SportsDataverse contributors, CC BY 4.0 (https://creativecommons.org/licenses/by/4.0/). Player game records transformed into PikBot estimates.'
    if g.membership_access == 'trial':
        result['picks'] = [p for p in result['picks'] if p['team_review']['approved']][:3]
        if not result['picks']:
            return jsonify(error='No team-approved picks are available. PikBot will not force daily recommendations while lineup checks and accuracy validation are incomplete.'), 404
        result['entries'] = []
        result['daily_board'] = True
        result['selected_at'] = now.isoformat()
        result['disclaimer'] += ' Your fixed daily selections. Lines and estimates were captured at the selection time; no additional trial picks are revealed today.'
        result = trial_daily_board(trial_public_board(result))
        result = trial_public_board(result)
    else:
        try:
            save_member_pick_board(result['picks'], now, bookmaker)
        except psycopg.Error:
            app.logger.warning('Could not save the live pick board for results.')
            return jsonify(error='Pick history is temporarily unavailable. Please try again shortly.'), 503
    return jsonify(result)



@app.post('/api/research/edge-screen')
@premium_required
def optional_edge_screen():
    """Separate, non-persistent manual research check; does not issue picks."""
    import edge_guardrails
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error='Provide a JSON object.'), 400
    if len(str(payload)) > 4096:
        return jsonify(error='Input too large.'), 400
    return jsonify(edge_guardrails.screen(payload))



def gamecast_plus_required(fn):
    """GameCast is limited to verified owner and paid Plus accounts."""
    from functools import wraps
    @wraps(fn)
    def wrapped(*args, **kwargs):
        record = account()
        if not record:
            return jsonify(error='Sign in required.'), 401
        if not broadcast_entitlement(record):
            return jsonify(error='GameCast requires PikBot Plus or owner access.'), 403
        return fn(*args, **kwargs)
    return wrapped


@app.get('/api/providers/basketball/status')
@owner_required
def basketball_provider_status():
    """Check BasketballAPI credentials without exposing the secret or consuming game quota."""
    key = os.getenv('BASKETBALL_API_KEY', '').strip()
    if not key:
        return jsonify(configured=False, connected=False,
                       message='BASKETBALL_API_KEY is missing in Render.'), 503
    try:
        response = requests.get(
            'https://api.basketballapi.net/v1/usage',
            headers={'Authorization': 'Bearer ' + key, 'Accept': 'application/json'},
            timeout=8,
        )
        if response.status_code in (401, 403):
            return jsonify(configured=True, connected=False,
                           message='Provider rejected the API key.'), 502
        if not response.ok:
            return jsonify(configured=True, connected=False,
                           message='Provider returned HTTP ' + str(response.status_code)), 502
        payload = response.json().get('data') or {}
        return jsonify(configured=True, connected=True,
                       plan=payload.get('plan'), remaining=payload.get('remaining'),
                       calls_today=payload.get('calls_today'),
                       message='BasketballAPI authentication succeeded.')
    except (requests.RequestException, ValueError, TypeError, AttributeError):
        return jsonify(configured=True, connected=False,
                       message='BasketballAPI is temporarily unreachable.'), 503


GAMECAST_SPORTS = {
    'NBA': 'NBA', 'NFL': 'NFL', 'MLB': 'MLB', 'NHL': 'NHL',
    'COLLEGE FOOTBALL': 'NCAAF', 'COLLEGE BASKETBALL': 'NCAAB',
    'WOMENS COLLEGE BASKETBALL': 'Women’s NCAAB', 'UFC': 'UFC', 'WNBA': 'WNBA',
}
GAMECAST_LEAGUES = {sport: league for sport, (league, _) in pick_results.LEAGUES.items()}
GAMECAST_LEAGUES.update({'UFC': 'mma/ufc',
                        'WOMENS COLLEGE BASKETBALL': 'basketball/womens-college-basketball'})


def gamecast_schedule(sport, day):
    from zoneinfo import ZoneInfo
    local = datetime.now(ZoneInfo('America/New_York')).date() - timedelta(days=day == 'yesterday')
    events = pick_results.scoreboard(GAMECAST_LEAGUES[sport], local.strftime('%Y%m%d'),
                                     int(datetime.now(timezone.utc).timestamp()) // 60)
    for event in events:
        competitions = event.get('competitions') or []
        if sport != 'UFC':
            competitions = competitions[:1]
        for competition in competitions:
            if competition.get('id'):
                yield event, competition


def gamecast_teams(competition):
    teams = []
    for competitor in sorted(competition.get('competitors') or [],
                             key=lambda item: item.get('homeAway') == 'home'):
        team = competitor.get('team') or competitor.get('athlete') or {}
        logos = team.get('logos') or []
        score = competitor.get('score')
        if isinstance(score, dict):
            score = score.get('displayValue')
        teams.append({
            'id': str(team.get('id') or competitor.get('id') or ''),
            'name': team.get('displayName') or 'Competitor',
            'short': team.get('abbreviation') or team.get('shortName'),
            'logo': team.get('logo') or (logos[0].get('href') if logos else None),
            'color': team.get('color'), 'score': score, 'home_away': competitor.get('homeAway'),
            'winner': competitor.get('winner') is True,
        })
    return teams


def gamecast_official_page(links):
    return next((link['href'] for link in links
                 if str(link.get('href', '')).startswith('https://www.espn.com/')), None)


def gamecast_free_broadcast(sport, state, competition, summary=None):
    if state != 'in' or sport not in ('COLLEGE FOOTBALL', 'COLLEGE BASKETBALL',
                                     'WOMENS COLLEGE BASKETBALL'):
        return None
    records = [*(competition.get('broadcasts') or []), *(competition.get('geoBroadcasts') or []),
               *((summary or {}).get('broadcasts') or [])]
    for record in records:
        names = [
            record.get('name'), (record.get('media') or {}).get('shortName'),
            *(record.get('names') or []),
        ]
        if any(isinstance(name, str) and name.strip().casefold() == 'nec front row'
               for name in names):
            return {'name': 'NEC Front Row', 'url': 'https://necfrontrow.com/'}
    return None


@app.get('/api/live/games')
@gamecast_plus_required
def live_games_browser():
    """Observed schedule and scores for the selected Eastern day."""
    sport = request.args.get('sport', 'NBA').upper()
    day = request.args.get('day', 'today')
    if sport not in GAMECAST_LEAGUES or day not in ('today', 'yesterday'):
        return jsonify(error='Choose a supported sport and day.'), 400
    try:
        games = []
        for event, competition in gamecast_schedule(sport, day):
            teams = gamecast_teams(competition)
            state = (competition.get('status') or event.get('status') or {}).get('type') or {}
            games.append({
                'id': str(competition['id']), 'name': ' vs '.join(t['name'] for t in teams)
                if sport == 'UFC' else event.get('name', 'Game'), 'teams': teams,
                'starts_at': competition.get('date') or event.get('date'),
                'status': state.get('description', 'Scheduled'), 'state': state.get('state', 'pre'),
                'official_recap': gamecast_official_page(event.get('links') or []),
                'free_broadcast': gamecast_free_broadcast(sport, state.get('state'), competition),
            })
        return jsonify(sport=sport, day=day, games=games)
    except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError):
        return jsonify(error='The scoreboard is temporarily unavailable.'), 503


@app.get('/watch')
@gamecast_plus_required
def watch_page():
    sport = request.args.get('sport', 'NFL').upper()
    event_id = request.args.get('event_id', '')
    day = request.args.get('day', 'today')
    live_only = request.args.get('view') == 'live'
    if live_only:
        day = 'today'
        event_id = ''
    if sport not in GAMECAST_LEAGUES or day not in ('today', 'yesterday'):
        return jsonify(error='Invalid game selection.'), 400
    if event_id and (not event_id.isascii() or not event_id.isdecimal() or len(event_id) > 20):
        # Older dashboard links carried IDs from the pregame offers provider.
        from urllib.parse import urlencode
        return redirect('/watch?' + urlencode({'sport': sport, 'day': day}))
    return render_template('watch.html', sport=sport, sports=GAMECAST_SPORTS, event_id=event_id, day=day,
                           owner=private_paid_test(account()), live_only=live_only)


def basketball_lineups(boxscore, plays, pregame):
    """Use provider on-court flags and reconstruct earlier groups from recorded substitutions."""
    roster, on_court, starters = {}, {}, {}
    for team in boxscore.get('players') or []:
        team_id = str((team.get('team') or {}).get('id') or '')
        if not team_id:
            continue
        active, starting = [], []
        for group in team.get('statistics') or []:
            for row in group.get('athletes') or []:
                athlete = row.get('athlete') or {}
                player_id = str(athlete.get('id') or '')
                if not player_id or not athlete.get('displayName') or player_id in roster:
                    continue
                headshot = athlete.get('headshot')
                number = athlete.get('jersey')
                if number is None:
                    number = row.get('jersey')
                roster[player_id] = {'name': athlete['displayName'], 'short': athlete.get('shortName'),
                                     'number': number, 'photo': headshot.get('href') if isinstance(headshot, dict) else headshot,
                                     'position': (athlete.get('position') or {}).get('abbreviation'),
                                     'team': team_id}
                if row.get('active') is True:
                    active.append(player_id)
                if row.get('starter') is True:
                    starting.append(player_id)
        if len(active) == 5:
            on_court[team_id] = active
        if len(starting) == 5:
            starters[team_id] = starting

    history = {}
    first = next((p for p in plays if isinstance(p, dict)), {})
    # A feed that starts midgame can't reliably replay substitutions from tipoff.
    if (first.get('type') or {}).get('text') in ('Jump Ball', 'Start Game', 'Game Start', 'Start Period') or (
            (first.get('period') or {}).get('number') == 1 and
            (first.get('clock') or {}).get('displayValue') in ('10:00', '12:00', '20:00')):
        running = {team_id: ids.copy() for team_id, ids in starters.items()}
        for index, play in enumerate(plays):
            if not isinstance(play, dict):
                continue
            team_id = str((play.get('team') or {}).get('id') or '')
            if team_id in running and (play.get('type') or {}).get('text') == 'Substitution':
                members = running[team_id]
                participants = play.get('participants') or []
                if len(participants) != 2:
                    running.pop(team_id)
                else:
                    incoming, outgoing = [str((p.get('athlete') or {}).get('id') or '') for p in participants]
                    if outgoing in members and incoming not in members and roster.get(incoming, {}).get('team') == team_id:
                        members[members.index(outgoing)] = incoming
                    else:
                        running.pop(team_id)
            if index >= len(plays) - 100 and play.get('id'):
                history[str(play['id'])] = {key: ids.copy() for key, ids in running.items()}
        for team_id, ids in running.items():
            on_court.setdefault(team_id, ids)
    return roster, starters if pregame else on_court, history


@lru_cache(maxsize=16)
def gamecast_summary(league, event_id, _window):
    return pick_results.fetch(league, 'summary', event=event_id), datetime.now(timezone.utc).isoformat()


@app.get('/api/live/gamecast')
@gamecast_plus_required
def live_gamecast():
    """Observed game facts and play-by-play from the scoreboard provider."""
    sport = request.args.get('sport', '').upper()
    event_id = request.args.get('event_id', '')
    day = request.args.get('day', 'today')
    if (sport not in GAMECAST_LEAGUES or day not in ('today', 'yesterday')
            or not event_id.isascii() or not event_id.isdecimal() or len(event_id) > 20):
        return jsonify(error='Invalid GameCast selection.'), 400
    try:
        checked_at = datetime.now(timezone.utc)
        observed_at = checked_at.isoformat()
        if sport == 'UFC':
            # The UFC scoreboard groups individual fights inside event cards.
            fight = next(((event, comp) for event, comp in gamecast_schedule(sport, day)
                          if str(comp['id']) == event_id), None)
            if not fight:
                return jsonify(error='Fight details are unavailable for this date.'), 404
            event, competition = fight
            summary = {}
            links = event.get('links') or []
        else:
            summary, observed_at = gamecast_summary(GAMECAST_LEAGUES[sport], event_id, int(checked_at.timestamp()) // 5)
            header = summary.get('header') or {}
            competition = next((comp for comp in header.get('competitions') or []
                                if str(comp.get('id')) == event_id), None)
            if not competition:
                return jsonify(error='Game details are unavailable.'), 404
            links = header.get('links') or []
        status = competition.get('status') or {}
        state = status.get('type') or {}
        teams = gamecast_teams(competition)
        raw = summary.get('plays') or []
        if isinstance(raw, dict):
            raw = raw.get('items') or raw.get('plays') or []
        drives = summary.get('drives') or {}
        if not raw:
            all_drives = (drives.get('previous') or []) + [drives.get('current') or {}]
            raw = [play for drive in all_drives for play in drive.get('plays') or []]
        boxscore = summary.get('boxscore') or {}
        basketball = sport in ('NBA', 'COLLEGE BASKETBALL', 'WOMENS COLLEGE BASKETBALL', 'WNBA')
        roster, lineups, lineup_history = basketball_lineups(boxscore, raw, state.get('state') == 'pre') if basketball else ({}, {}, {})
        plays = []
        seen = set()
        for play in reversed(raw):
            if not isinstance(play, dict):
                continue
            play_id = str(play.get('id') or '')
            text_value = play.get('text') or play.get('shortText')
            if not text_value or (play_id and play_id in seen):
                continue
            seen.add(play_id)
            clock = play.get('clock') or {}
            period = play.get('period') or {}
            coordinate = play.get('coordinate') or {}
            x, y = coordinate.get('x'), coordinate.get('y')
            court = (basketball
                     and isinstance(x, (int, float)) and isinstance(y, (int, float))
                     and 0 <= x <= 50 and 0 <= y <= 47)
            plays.append({'id': play_id, 'text': str(text_value)[:450],
                          'clock': clock.get('displayValue') if isinstance(clock, dict) else clock,
                          'period': period.get('number') if isinstance(period, dict) else period,
                          'scoring': bool(play.get('scoringPlay')),
                          'shot': bool(play.get('shootingPlay')),
                          'team': str((play.get('team') or {}).get('id') or ''),
                          'court': [x, y] if court else None,
                          'reported_at': play.get('wallclock'),
                          'kind': (play.get('type') or {}).get('text')})
            if sport in ('NFL', 'COLLEGE FOOTBALL'):
                yards = play.get('statYardage')
                if type(yards) in (int, float) and -99 <= yards <= 99:
                    plays[-1]['yards'] = yards
            if basketball:
                participants = play.get('participants') or []
                actor = (participants[0].get('athlete') or {}).get('id') if participants else None
                plays[-1].update(actor=str(actor) if actor else None, lineup=lineup_history.get(play_id, {}))
            if len(plays) == 80:
                break

        stats = {}
        for entry in boxscore.get('teams') or []:
            team_id = str((entry.get('team') or {}).get('id') or '')
            for item in entry.get('statistics') or []:
                key = item.get('name')
                if key and item.get('displayValue') is not None:
                    row = stats.setdefault(key, {'label': item.get('label') or key, 'values': {}})
                    row['values'][team_id] = item['displayValue']
        stat_priority = ('totalYards', 'netPassingYards', 'rushingYards', 'firstDowns', 'possessionTime')
        for key in reversed(stat_priority):
            if key in stats:
                stats = {key: stats[key], **stats}
        leaders = []
        for entry in summary.get('leaders') or []:
            for category in entry.get('leaders') or []:
                player = next(iter(category.get('leaders') or []), {})
                athlete = player.get('athlete') or {}
                if athlete.get('displayName') and player.get('displayValue'):
                    headshot = athlete.get('headshot')
                    leaders.append({'name': athlete['displayName'], 'stat': category.get('displayName'),
                                    'value': player['displayValue'],
                                    'photo': headshot.get('href') if isinstance(headshot, dict) else headshot})
        venue = (summary.get('gameInfo') or {}).get('venue') or {}
        broadcasts = [entry.get('media', {}).get('shortName')
                      for entry in competition.get('broadcasts') or []]
        return jsonify(
            sport=sport, event_id=event_id, teams=teams, state=state.get('state'),
            status=state.get('description', 'Unknown'), detail=state.get('shortDetail'),
            clock=status.get('displayClock'), period=status.get('period'),
            venue=venue.get('fullName'), broadcasts=[name for name in broadcasts if name],
            free_broadcast=gamecast_free_broadcast(sport, state.get('state'), competition, summary),
            official_page=gamecast_official_page(links), drive=(drives.get('current') or {}).get('description'),
            team_stats=list(stats.values()), leaders=leaders, plays=plays, roster=roster, lineups=lineups,
            observed_at=observed_at,
        )
    except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError, IndexError):
        return jsonify(error='The GameCast feed is temporarily unavailable.'), 503


@app.get('/api/live/game-stats')
@gamecast_plus_required
def live_game_stats_browser():
    sport = request.args.get('sport','').upper()
    event_id = request.args.get('event_id','')
    if sport not in pick_results.LEAGUES or not event_id.isdigit() or len(event_id)>20:
        return jsonify(error='Invalid game selection.'),400
    try:
        league, supported = pick_results.LEAGUES[sport]
        summary = pick_results.fetch(league,'summary',event=event_id)
        competitions = summary.get('header',{}).get('competitions',[])
        if len(competitions)!=1:
            return jsonify(error='Box score not available.'),404
        game = competitions[0]
        box = summary.get('boxscore',{}).get('players',[])
        names = sorted({r.get('athlete',{}).get('displayName') for team in box
                        for group in team.get('statistics',[])
                        for r in group.get('athletes',[])
                        if r.get('athlete',{}).get('displayName')})
        players = []
        for name in names:
            stats = {stat:pick_results.actual_stat({'sport':sport,'stat':stat,'player':name},box)
                     for stat in supported}
            stats = {key:value for key,value in stats.items() if value is not None}
            if stats:
                players.append({'player':name,'stats':stats})
        competitors=game.get('competitors',[])
        return jsonify(status=game.get('status',{}).get('type',{}).get('description','Unknown'),
                       teams=[{'team':t.get('team',{}).get('displayName','Team'),'score':t.get('score')} for t in competitors],
                       players=players,observed_at=datetime.now(timezone.utc).isoformat(),
                       note='Verified provider box score. Stats may lag live play.')
    except (requests.RequestException,ValueError,KeyError,TypeError,AttributeError):
        return jsonify(error='Box score provider unavailable.'),503


@app.get('/api/today/performance')
@premium_required
def current_performance():
    if g.membership_access == 'trial':
        return jsonify(error='Live performance research requires paid membership.'), 403
    sport = request.args.get('sport', '')
    if sport not in today.SPORTS:
        return jsonify(error='Choose a supported sport.'), 400
    try:
        now = datetime.now(timezone.utc)
        game = next((r for r in today.today_events(sport,now)
                     if r['id'] == request.args.get('event_id')), None)
        if not game:
            return jsonify(error='Choose a matchup from today’s schedule.'), 404
        matchup = ' at '.join((game['away_team'],game['home_team']))
        data = pick_results.live_performance(sport,matchup,game['commence_time'],int(now.timestamp())//30)
        if not data:
            return jsonify(error='A unique current box score is not available for this matchup.'), 404
        return jsonify(data)
    except (today.FeedError,requests.RequestException,ValueError,KeyError,TypeError):
        return jsonify(error='Current performance data is unavailable. No live pick has been generated.'), 503


PICK_SNAPSHOT_FIELDS = {'sport', 'player', 'stat', 'line', 'side', 'event_id', 'matchup', 'starts_at'}
# Repeated views of an identical prediction share one result.
PICK_IDENTITY_SQL = """jsonb_build_array(
    pick->>'sport', pick->>'event_id', COALESCE(pick->>'bookmaker', 'PrizePicks'),
    pick->>'player', pick->>'stat', pick->'line', pick->>'side'
)"""


def save_member_pick_board(picks, now, bookmaker=today.DEFAULT_BOOK):
    event_id = picks[0]['event_id']
    if not event_id or not today.timestamp(picks[0].get('starts_at')):
        return
    email = g.member_email
    day = now.astimezone(pick_results.EASTERN).date()
    fields = PICK_SNAPSHOT_FIELDS | {'bookmaker', 'p_raw', 'team_review', 'line_updated_at', 'market_review'}
    board_key = event_id if bookmaker == today.DEFAULT_BOOK else f'{event_id}:{bookmaker}'
    payload = {'picks': [{key: value for key, value in pick.items() if key in fields}
                         for pick in picks if pick['event_id'] == event_id]}
    with database() as conn:
        conn.execute('DELETE FROM pikbot_member_pick_boards WHERE email=%s AND pick_day<%s',
                     (email, day - timedelta(days=30)))
        conn.execute(f"""INSERT INTO pikbot_member_pick_boards AS board (email, pick_day, event_id, payload)
            VALUES (%s,%s,%s,%s)
            ON CONFLICT (email, pick_day, event_id) DO UPDATE
            SET payload = jsonb_set(board.payload, '{{picks}}', (
                SELECT jsonb_agg(pick ORDER BY pick_order)
                FROM (
                    SELECT DISTINCT ON ({PICK_IDENTITY_SQL}) pick, pick_order
                    FROM jsonb_array_elements((board.payload->'picks') || (EXCLUDED.payload->'picks'))
                    WITH ORDINALITY AS saved(pick, pick_order)
                    ORDER BY {PICK_IDENTITY_SQL}, (pick ? 'p_raw') DESC, pick_order
                ) unique_picks
            ))
            WHERE NOT ((board.payload->'picks') @> (EXCLUDED.payload->'picks'))""",
                     (email, day, board_key, psycopg.types.json.Jsonb(payload)))



@app.get('/api/owner/pick-result-players')
@owner_required
def pick_result_players():
    platform=request.args.get('platform','all').lower().strip()
    day=request.args.get('day','yesterday')
    if platform not in ('all','prizepicks','fanduel','underdog','pick6','draftkings','betmgm') or day not in ('recent','today','yesterday'):
        return jsonify(error='Invalid filter.'),400
    now=datetime.now(timezone.utc)
    cutoff,end=now-timedelta(days=2),now
    if day!='recent':
        eastern=pick_results.EASTERN
        midnight=datetime.combine(now.astimezone(eastern).date(),datetime.min.time(),tzinfo=eastern)
        cutoff,end=(midnight-timedelta(days=1),midnight) if day=='yesterday' else (midnight,now)
    first_day=cutoff.astimezone(pick_results.EASTERN).date()
    with database() as conn:
        rows=conn.execute("""WITH boards AS (
          SELECT payload FROM pikbot_trial_daily_board WHERE pick_day >= %s
          UNION ALL SELECT payload FROM pikbot_member_pick_boards WHERE pick_day >= %s
        ) SELECT DISTINCT pick->>'player' AS player FROM boards
          CROSS JOIN LATERAL jsonb_array_elements(payload->'picks') AS pick
          WHERE NULLIF(pick->>'starts_at','')::timestamptz >= %s
            AND NULLIF(pick->>'starts_at','')::timestamptz < %s
            AND (%s='all' OR LOWER(COALESCE(pick->>'bookmaker',''))=%s)
            AND NULLIF(TRIM(pick->>'player'),'') IS NOT NULL
          ORDER BY player LIMIT 2000""",(first_day,first_day,cutoff,end,platform,platform)).fetchall()
    return jsonify(players=[r['player'] for r in rows])


@app.get('/api/picks/temperature')
@premium_required
def pick_temperature():
    """Observed win rates for distinct saved player/platform picks; not future probabilities."""
    now = datetime.now(timezone.utc)
    since = now - timedelta(days=30)
    with database() as conn:
        rows = conn.execute(f"""WITH boards AS (
            SELECT pick_day, payload FROM pikbot_trial_daily_board WHERE pick_day >= %s
            UNION ALL
            SELECT pick_day, payload FROM pikbot_member_pick_boards WHERE pick_day >= %s
        ), candidates AS (
            SELECT pick, pick_day, pick_order, {PICK_IDENTITY_SQL} AS identity,
                   NULLIF(pick->>'starts_at','')::timestamptz AS starts_at
            FROM boards CROSS JOIN LATERAL jsonb_array_elements(payload->'picks')
                WITH ORDINALITY AS saved(pick, pick_order)
        ), unique_picks AS (
            SELECT DISTINCT ON (identity) pick, starts_at, identity
            FROM candidates WHERE starts_at >= %s AND starts_at < %s
            ORDER BY identity, (pick ? 'p_raw') DESC, pick_day, pick_order, pick
        )
        SELECT pick FROM unique_picks ORDER BY starts_at DESC, identity LIMIT 1000""",
        (since.astimezone(pick_results.EASTERN).date(), since.astimezone(pick_results.EASTERN).date(), since, now)).fetchall()
    graded = pick_results.grade([dict(row['pick']) for row in rows], now)
    grouped = {}
    for pick in graded:
        if pick.get('result') not in ('WIN', 'LOSS'):
            continue
        player = str(pick.get('player') or '').strip()
        platform = str(pick.get('bookmaker') or '').strip().lower()
        if not player or not platform:
            continue
        key = (player, platform)
        entry = grouped.setdefault(key, {'player':player, 'platform':platform, 'wins':0, 'losses':0})
        entry['wins' if pick['result'] == 'WIN' else 'losses'] += 1
    hot, cold = [], []
    for entry in grouped.values():
        total = entry['wins'] + entry['losses']
        if total < 10:
            continue
        entry['win_rate'] = round(100 * entry['wins'] / total, 1)
        if entry['win_rate'] >= 75:
            hot.append(entry)
        elif entry['win_rate'] <= 30:
            cold.append(entry)
    hot.sort(key=lambda x:(-x['win_rate'],-x['wins'],x['player']))
    cold.sort(key=lambda x:(x['win_rate'],-(x['wins']+x['losses']),x['player']))
    # Attach current saved selections to the historical player/platform rates.
    # Never present a historical pick as a current line.
    with database() as conn:
        current_rows = conn.execute(f"""WITH boards AS (
            SELECT pick_day, payload FROM pikbot_trial_daily_board WHERE pick_day >= %s
            UNION ALL
            SELECT pick_day, payload FROM pikbot_member_pick_boards WHERE pick_day >= %s
        ), candidates AS (
            SELECT pick, pick_day, pick_order, {PICK_IDENTITY_SQL} AS identity,
                   NULLIF(pick->>'starts_at','')::timestamptz AS starts_at
            FROM boards CROSS JOIN LATERAL jsonb_array_elements(payload->'picks')
                WITH ORDINALITY AS saved(pick, pick_order)
        )
        SELECT DISTINCT ON (identity) pick, starts_at FROM candidates
        WHERE starts_at >= %s AND starts_at < %s
        ORDER BY identity, (pick ? 'p_raw') DESC, pick_day, pick_order, pick
        LIMIT 500""",
        ((now - timedelta(days=1)).astimezone(pick_results.EASTERN).date(),
         (now - timedelta(days=1)).astimezone(pick_results.EASTERN).date(),
         now - timedelta(hours=6), now + timedelta(days=2))).fetchall()
    ratings = {(x['player'].casefold(), x['platform']): (kind,x)
               for kind,items in (('hot',hot),('cold',cold)) for x in items}
    live = {'hot':[], 'cold':[]}
    for row in current_rows:
        pick = row['pick']
        key = (str(pick.get('player') or '').strip().casefold(),
               str(pick.get('bookmaker') or '').strip().lower())
        match = ratings.get(key)
        if not match:
            continue
        kind, rating = match
        starts = row['starts_at']
        if starts is None:
            continue
        live[kind].append({
            'player':rating['player'], 'platform':rating['platform'],
            'sport':pick.get('sport'), 'stat':pick.get('stat'),
            'side':pick.get('side'), 'line':pick.get('line'),
            'starts_at':starts.isoformat(),
            'status':'LIVE' if starts <= now else 'UPCOMING',
            'win_rate':rating['win_rate'], 'wins':rating['wins'],
            'losses':rating['losses']
        })
    return jsonify(hot=live['hot'], cold=live['cold'], minimum_graded=10, period_days=30,
                   checked_at=now.isoformat(),
                   note='Live/upcoming saved picks matched to player-platform historical win rates from the past 30 days (latest 1,000 graded candidates). LIVE means the scheduled start passed, not that the game feed confirms play. Rates are historical, not predictions. Refresh for updates.')


@app.get('/api/owner/pick-results')
@owner_required
def previous_pick_results():
    page = request.args.get('page', 0, type=int)
    if not 0 <= page <= (2**63 - 1) // pick_results.PAGE_SIZE:
        return jsonify(error='Invalid results page.'), 400
    day = request.args.get('day', 'recent')
    if day not in ('recent', 'today', 'yesterday'):
        return jsonify(error='Invalid results day.'), 400

    platform = request.args.get('platform', 'all').lower().strip()
    allowed = ('all','prizepicks','fanduel','underdog','pick6','draftkings','betmgm')
    if platform not in allowed:
        return jsonify(error='Invalid platform.'), 400
    player = request.args.get('player', '').strip()
    if len(player) > 120:
        return jsonify(error='Invalid player name.'), 400
    now = datetime.now(timezone.utc)
    eastern = pick_results.EASTERN
    cutoff, end = now - timedelta(days=2), now
    first_day = cutoff.astimezone(eastern).date()
    if day != 'recent':
        today_eastern = now.astimezone(eastern).date()
        midnight = datetime.combine(today_eastern, datetime.min.time(), tzinfo=eastern)
        if day == 'yesterday':
            cutoff, end = midnight - timedelta(days=1), midnight
        else:
            cutoff = midnight
    with database() as conn:
        rows = conn.execute(f"""WITH boards AS (
                SELECT pick_day, payload FROM pikbot_trial_daily_board WHERE pick_day >= %s
                UNION ALL
                SELECT pick_day, payload FROM pikbot_member_pick_boards WHERE pick_day >= %s
            ), candidates AS (
                SELECT pick, pick_day, pick_order, {PICK_IDENTITY_SQL} AS identity,
                       NULLIF(pick->>'starts_at', '')::timestamptz AS starts_at
                FROM boards
                CROSS JOIN LATERAL jsonb_array_elements(payload->'picks')
                    WITH ORDINALITY AS saved(pick, pick_order)
            ), unique_picks AS (
                SELECT DISTINCT ON (identity) pick, identity, starts_at
                FROM candidates WHERE starts_at >= %s AND starts_at < %s
                    AND (%s = 'all' OR LOWER(COALESCE(pick->>'bookmaker','')) = %s)
                    AND (%s = '' OR LOWER(COALESCE(pick->>'player','')) = LOWER(%s))
                ORDER BY identity, (pick ? 'p_raw') DESC, pick_day, pick_order, pick
            )
            SELECT pick FROM unique_picks ORDER BY starts_at DESC, identity
            LIMIT %s OFFSET %s""", (first_day, first_day, cutoff, end, platform, platform, player, player,
                                    pick_results.PAGE_SIZE + 1, page * pick_results.PAGE_SIZE)).fetchall()
    picks = [row['pick'] for row in rows[:pick_results.PAGE_SIZE]]
    finished = [pick for pick in pick_results.grade(picks, now)
                if pick['result'] in ('WIN', 'LOSS', 'PUSH', 'VOID')]
    return jsonify(picks=finished, has_more=len(rows) > pick_results.PAGE_SIZE,
                   checked_at=now.isoformat())


def trial_public_board(board):
    return {
        'picks': [{key: value for key, value in pick.items() if key in PICK_SNAPSHOT_FIELDS}
                  for pick in board.get('picks', [])[:3]],
        'entries': [], 'daily_board': True, 'selected_at': board.get('selected_at'),
        'source': 'PikBot daily selections',
        'disclaimer': 'Your daily trial selections. Lines are captured at selection time. Full analysis is available with paid access.',
    }


def pick_reason(pick):
    line, projection = float(pick['line']), float(pick['projection'])
    side = pick['side']
    games = pick.get('recent_games') or []
    hits = sum(float(game['value']) > line if side == 'MORE' else float(game['value']) < line for game in games)
    comparison = 'above' if projection > line else 'below' if projection < line else 'at'
    text = (f"{side} {line:g} {pick['stat']}: the weighted model projects {projection:.1f}, "
            f"{abs(projection-line):.1f} {comparison} the listed line, using {pick['games']} completed games.")
    if games:
        text += f" In the last {len(games)} games, {hits} finished on this side of that line."
    playing_time = pick.get('playing_time')
    if playing_time:
        text += (f" Playing time averaged {playing_time['recent_average']:.1f} minutes over the last three games. "
                 f"The model estimates {playing_time['projected']:.1f} minutes.")
        if playing_time['adjusted']:
            text += " The stat projection adjusts for the recent change in minutes."
    return text + ' Research only. Team review withholds recommendation approval because confirmed injuries, lineups, and forward accuracy validation are missing.'


@app.get('/api/odds-feed-check')
@owner_required
def odds_feed_check():
    with today.LOCK:
        result = check_odds_feed(today.bucket(60))
    return jsonify(result)


@lru_cache(maxsize=2)
def check_odds_feed(_window):
    try:
        slate = today.events('NBA', today.bucket(30))
        now = datetime.now(timezone.utc)
        event = next((item for item in slate
                      if (start := today.timestamp(item.get('commence_time'))) and start > now), None)
        if not event:
            return {'key_accepted': True, 'prizepicks_verified': False, 'reason': 'No upcoming NBA game to test.'}
        payload = today.event_offers('NBA', event['id'], _window)
        if payload.get('error'):
            return {'key_accepted': True, 'prizepicks_verified': False, 'reason': payload['error']}
        count = sum(len(market.get('outcomes', []))
                    for book in payload.get('bookmakers', []) if book.get('key') == 'prizepicks'
                    for market in book.get('markets', []))
        return {'key_accepted': True, 'prizepicks_verified': bool(count), 'outcomes': count,
                'reason': None if count else 'No PrizePicks outcomes returned for the tested NBA game.'}
    except today.FeedError as exc:
        return {'key_accepted': False, 'prizepicks_verified': False, 'reason': str(exc)}


@lru_cache(maxsize=2)
def check_college_feeds(_window):
    key = os.getenv('COLLEGE_DATA_API_KEY')
    if not key:
        return {'configured': False}
    now = datetime.now(timezone.utc)
    # Check a completed window so provider access can be tested out of season.
    february = datetime(now.year - (now.month < 3), 2, 1, tzinfo=timezone.utc)
    targets = {
        'college_basketball': ('https://api.collegebasketballdata.com/games/players', {
            'startDateRange': february.isoformat(),
            'endDateRange': (february + timedelta(days=1)).isoformat(),
        }),
        'college_football': ('https://api.collegefootballdata.com/games/players', {
            'year': now.year - (now.month < 9), 'week': 1,
            'seasonType': 'regular', 'classification': 'fbs',
        }),
    }

    def check(item):
        name, (url, params) = item
        try:
            response = requests.get(url, params=params, headers={'Authorization': 'Bearer ' + key}, timeout=10)
            data = response.json() if response.ok else None
            records = sum(isinstance(row, dict) and bool(row.get('players') or row.get('teams'))
                          for row in data) if isinstance(data, list) else 0
            return name, {'http_status': response.status_code, 'box_score_records': records,
                          'verified': bool(records)}
        except (requests.RequestException, ValueError):
            return name, {'verified': False, 'error': 'Provider request failed or returned invalid JSON.'}

    with ThreadPoolExecutor(max_workers=2) as pool:
        return {'configured': True, **dict(pool.map(check, targets.items()))}


@app.get('/api/college-feed-check')
@owner_required
def college_feed_check():
    with today.LOCK:
        return jsonify(check_college_feeds(today.bucket(60)))


@lru_cache(maxsize=1)
def check_sports_coverage(_day):
    now = datetime.now(timezone.utc)
    active = set(today.active_sports(today.bucket(30)))

    def check(sport):
        if sport not in active:
            return sport, {'status': 'not_in_active_catalog'}
        try:
            slate = today.events(sport, today.bucket(30))
            event = next((item for item in slate
                          if (start := today.timestamp(item.get('commence_time'))) and start > now), None)
            if not event:
                return sport, {'status': 'no_upcoming_game'}
            payload = today.event_offers(sport, event['id'], today.bucket(60))
            if payload.get('error'):
                return sport, {'status': 'provider_error', 'reason': payload['error']}
            count = sum(len(market.get('outcomes', []))
                        for book in payload.get('bookmakers', []) if book.get('key') == 'prizepicks'
                        for market in book.get('markets', []))
            return sport, {'status': 'lines_found' if count else 'no_lines_for_tested_game',
                           'outcomes': count, 'game_time': event.get('commence_time')}
        except today.FeedError as exc:
            return sport, {'status': 'provider_error', 'reason': str(exc)}

    with ThreadPoolExecutor(max_workers=7) as pool:
        return dict(pool.map(check, today.SPORTS))


@app.get('/api/sports-coverage-check')
@owner_required
def sports_coverage_check():
    try:
        with today.LOCK:
            coverage = check_sports_coverage(datetime.now(timezone.utc).date())
        return jsonify(coverage)
    except today.FeedError as exc:
        return jsonify(error=str(exc)), 503


@lru_cache(maxsize=1)
def check_dunk_history(day):
    if not (os.getenv('DUNKAPI_API_KEY') or os.getenv('DUNKAPI_KEY')):
        return {'configured': False, 'verified': False}
    try:
        player = player_history.dunk_player_id('nba', 'Jayson Tatum')
        if not player:
            return {'configured': True, 'verified': False, 'reason': 'Player lookup returned no unique match.'}
        now = datetime.now(timezone.utc)
        season = now.year + int(now.month >= 9)
        games = player_history.dunk_games('nba', player, season, day)
        if not games:
            games = player_history.dunk_games('nba', player, season - 1, day)
        count = sum(game.get('result') in {'W','L'} and not game.get('did_not_play')
                    and isinstance(game.get('pts'), (int,float)) for game in games)
        return {'configured': True, 'verified': bool(count), 'completed_games': count}
    except today.FeedError as exc:
        return {'configured': True, 'verified': False, 'reason': str(exc)}


@app.get('/api/dunk-feed-check')
@owner_required
def dunk_feed_check():
    with today.LOCK:
        return jsonify(check_dunk_history(datetime.now(timezone.utc).date().isoformat()))


@lru_cache(maxsize=8)
def check_next_projection(sport, _window):
    now = datetime.now(timezone.utc)
    try:
        offers = pd.DataFrame(today.offers(sport, now, next_slate=True))
        if offers.empty:
            return {'verified': False, 'reason': 'No fresh PrizePicks lines for the next upcoming matchup.'}
        history = player_history.load_history(sport, offers, now)
        modeled = predict(history, offers, include_history=True)
        if modeled.empty:
            return {'verified': False, 'lines': len(offers),
                    'reason': 'No lines matched enough recent player history.'}
        return {'verified': True, 'lines': len(offers),
                'modeled_offers': int(modeled['offer_id'].nunique()),
                'history_chart_verified': bool(modeled.iloc[0]['recent_games'])}
    except today.FeedError as exc:
        return {'verified': False, 'reason': str(exc)}
    except (OSError, ValueError, TypeError, KeyError):
        return {'verified': False, 'reason': 'The provider data could not be matched or scored.'}


@app.get('/api/pick-test')
@premium_required
def member_pick_test():
    """Today’s recorded, graded pregame predictions grouped by original line source."""
    if broadcast_entitlement(account()) not in ('plus', 'owner'):
        return jsonify(error='Pick Test is available to Plus and Owner accounts.'), 403
    from zoneinfo import ZoneInfo
    eastern = ZoneInfo('America/New_York')
    day = datetime.now(eastern).date()
    start = datetime.combine(day, datetime.min.time(), tzinfo=eastern).astimezone(timezone.utc)
    end = datetime.combine(day + timedelta(days=1), datetime.min.time(), tzinfo=eastern).astimezone(timezone.utc)
    with database() as conn:
        rows = conn.execute('''SELECT payload, result, actual, issued_at
            FROM pikbot_prediction_audit WHERE issued_at >= %s AND issued_at < %s
            ORDER BY issued_at DESC LIMIT 10000''', (start, end)).fetchall()
    by_platform = {}
    details = []
    for row in rows:
        pick = row['payload'] or {}
        source = str(pick.get('bookmaker') or 'unknown').lower()
        group = by_platform.setdefault(source, {'passed':0,'failed':0,'pending':0,'push':0,'void':0,'total':0})
        outcome = {'WIN':'passed','LOSS':'failed','PENDING':'pending','PUSH':'push','VOID':'void'}.get(row['result'], 'pending')
        group[outcome] += 1
        group['total'] += 1
        details.append({'platform':source,'sport':pick.get('sport'),'player':pick.get('player'),
                        'stat':pick.get('stat'),'side':pick.get('side'),'line':pick.get('line'),
                        'result':row['result'],'actual':row['actual']})
    totals = {name:sum(group[name] for group in by_platform.values()) for name in ('passed','failed','pending','push','void','total')}
    for group in [totals, *by_platform.values()]:
        settled = group['passed'] + group['failed']
        group['win_rate'] = round(100 * group['passed'] / settled, 1) if settled else None
    # Diagnose missed picks without attributing causes not supported by the record.
    for pick in details:
        if pick['result'] not in ('WIN', 'LOSS'):
            pick['analysis'] = 'Awaiting a verified final result.' if pick['result'] == 'PENDING' else 'Excluded from win/loss accuracy.'
        elif pick['result'] == 'WIN':
            pick['analysis'] = 'Recorded direction cleared the original platform line.'
        elif pick['actual'] is not None and isinstance(pick.get('line'), (int, float)):
            margin = round(abs(pick['actual'] - pick['line']), 2)
            pick['analysis'] = 'Missed original '+str(pick['platform'])+' line by '+str(margin)+' '+str(pick.get('stat') or 'units')+'. Root cause not established.'
        else:
            pick['analysis'] = 'Recorded pick lost. Original line or final stat requires verification.'
    # Separate correlated predictions by platform; no fabricated market coverage.
    platform_status = {name: ('graded' if values['passed'] + values['failed'] else 'ungraded')
                       for name, values in by_platform.items()}
    return jsonify(day=day.isoformat(), timezone='America/New_York', totals=totals,
                   platforms=by_platform, platform_status=platform_status, picks=details,
                   note='Only predictions saved before games and verified box-score results are counted. Pending results require settlement; unavailable platforms are not invented.')


@app.get('/api/next-projection-check')
@owner_required
def next_projection_check():
    sport = request.args.get('sport', 'NBA')
    if sport not in today.SPORTS:
        return jsonify(error='Choose a supported sport.'), 400
    return jsonify(check_next_projection(sport, today.bucket(60)))


@lru_cache(maxsize=4)
def check_additional_history(sport, _day):
    name = {'NHL': 'Connor McDavid', 'MLB': 'Bryce Harper'}[sport]
    try:
        history = player_history.additional_history(
            sport, pd.DataFrame({'player': [name]}), datetime.now(timezone.utc))
        return {'verified': not history.empty, 'records': len(history),
                'stats': sorted(history['stat'].unique().tolist())}
    except today.FeedError as exc:
        return {'verified': False, 'reason': str(exc)}


@app.get('/api/additional-feed-check')
@owner_required
def additional_feed_check():
    sport = request.args.get('sport', '')
    if sport not in player_history.ADDITIONAL_FEEDS:
        return jsonify(error='Choose NHL or MLB.'), 400
    return jsonify(check_additional_history(sport, datetime.now(timezone.utc).date().isoformat()))


def _record_scan_event(status, schedule, sport=None, bookmaker=None, fresh_offers=0, detail=None):
    """Persist bounded scanner telemetry; never persist credentials or wagers."""
    try:
        with database() as conn:
            conn.execute('''CREATE TABLE IF NOT EXISTS pikbot_scan_events (
                id BIGSERIAL PRIMARY KEY, scanned_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                status TEXT NOT NULL, sport TEXT, bookmaker TEXT,
                fresh_offers INTEGER NOT NULL DEFAULT 0, detail TEXT,
                active_windows JSONB NOT NULL DEFAULT '[]'::jsonb)''')
            conn.execute('''INSERT INTO pikbot_scan_events
                (status,sport,bookmaker,fresh_offers,detail,active_windows)
                VALUES (%s,%s,%s,%s,%s,%s::jsonb)''',
                (status,sport,bookmaker,fresh_offers,detail,
                 json.dumps(schedule.get('windows',[]))))
            conn.execute('''DELETE FROM pikbot_scan_events WHERE scanned_at < NOW() - INTERVAL '14 days' ''')
            conn.commit()
    except Exception:
        app.logger.exception('Scanner telemetry could not be persisted')


@app.get('/api/scan/history')
@owner_required
def scan_history():
    try:
        with database() as conn:
            conn.execute('''CREATE TABLE IF NOT EXISTS pikbot_scan_events (
                id BIGSERIAL PRIMARY KEY, scanned_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                status TEXT NOT NULL, sport TEXT, bookmaker TEXT,
                fresh_offers INTEGER NOT NULL DEFAULT 0, detail TEXT,
                active_windows JSONB NOT NULL DEFAULT '[]'::jsonb)''')
            rows=conn.execute('''SELECT scanned_at,status,sport,bookmaker,fresh_offers,detail,active_windows
                FROM pikbot_scan_events ORDER BY scanned_at DESC LIMIT 40''').fetchall()
        return jsonify(events=[{'time':r['scanned_at'].isoformat(),
            'status':r['status'],'sport':r['sport'],'bookmaker':r['bookmaker'],
            'fresh_offers':r['fresh_offers'],'detail':r['detail'],
            'active_windows':r['active_windows']} for r in rows],
            note='Scanner telemetry only. Fresh offers are not verified +EV picks.')
    except Exception:
        app.logger.exception('Scan history unavailable')
        return jsonify(error='Scan history unavailable'),503



# Sponsor inventory is owner-controlled; no sponsor is billed automatically.
def sponsor_table(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS pikbot_sponsors (
        id BIGSERIAL PRIMARY KEY, name TEXT NOT NULL, target_url TEXT NOT NULL,
        message TEXT NOT NULL, monthly_price INTEGER NOT NULL DEFAULT 49,
        start_date DATE NOT NULL, end_date DATE NOT NULL,
        active BOOLEAN NOT NULL DEFAULT FALSE, paid BOOLEAN NOT NULL DEFAULT FALSE,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")

@app.get('/api/sponsors/active')
def active_sponsor():
    if getattr(g, 'membership_access', None) in ('plus', 'owner'):
        return jsonify(sponsors=[])
    try:
        with database() as conn:
            sponsor_table(conn)
            rows=conn.execute("""SELECT name,target_url,message FROM pikbot_sponsors
                WHERE active AND paid AND CURRENT_DATE BETWEEN start_date AND end_date
                ORDER BY id DESC LIMIT 1""").fetchall()
        return jsonify(sponsors=[dict(row) for row in rows])
    except psycopg.Error:
        app.logger.exception('Sponsor inventory unavailable')
        return jsonify(sponsors=[])

@app.route('/api/owner/sponsors', methods=['GET','POST'])
@owner_required
def owner_sponsors():
    if request.method=='POST':
        check_csrf(request.headers.get('X-CSRF-Token'))
        data=request.get_json(silent=True) or {}
        name=str(data.get('name','')).strip()[:100]
        message=str(data.get('message','')).strip()[:220]
        url=str(data.get('target_url','')).strip()
        start=str(data.get('start_date',''))
        end=str(data.get('end_date',''))
        price=data.get('monthly_price',49)
        if not name or not message or not url.startswith('https://') or len(url)>500:
            return jsonify(error='Name, message and HTTPS sponsor URL are required.'),400
        try:
            from datetime import date
            if date.fromisoformat(end)<date.fromisoformat(start): raise ValueError()
            price=int(price)
            if price not in (49,99,199): raise ValueError()
            date.fromisoformat(start)
        except (ValueError,TypeError):
            return jsonify(error='Choose valid dates and a sponsorship package.'),400
        try:
            with database() as conn:
                sponsor_table(conn)
                conn.execute("""INSERT INTO pikbot_sponsors
                    (name,target_url,message,monthly_price,start_date,end_date)
                    VALUES (%s,%s,%s,%s,%s,%s)""",
                    (name,url,message,price,start,end))
            return jsonify(ok=True,note='Sponsor saved as inactive and unpaid until owner approval.'),201
        except psycopg.Error:
            app.logger.exception('Sponsor creation failed')
            return jsonify(error='Sponsor could not be saved.'),503
    try:
        with database() as conn:
            sponsor_table(conn)
            rows=conn.execute("""SELECT id,name,target_url,message,monthly_price,
                 start_date::text,end_date::text,active,paid FROM pikbot_sponsors
                 ORDER BY id DESC LIMIT 100""").fetchall()
        return jsonify(sponsors=[dict(row) for row in rows])
    except psycopg.Error:
        app.logger.exception('Sponsor listing failed')
        return jsonify(error='Sponsor list unavailable.'),503

@app.post('/api/owner/sponsors/<int:sponsor_id>/status')
@owner_required
def sponsor_status(sponsor_id):
    check_csrf(request.headers.get('X-CSRF-Token'))
    data=request.get_json(silent=True) or {}
    if not isinstance(data.get('active'),bool) or not isinstance(data.get('paid'),bool):
        return jsonify(error='Active and paid must be true or false.'),400
    try:
        with database() as conn:
            sponsor_table(conn)
            row=conn.execute("""UPDATE pikbot_sponsors SET active=%s,paid=%s
                WHERE id=%s RETURNING id""",(data['active'],data['paid'],sponsor_id)).fetchone()
        return jsonify(ok=bool(row)) if row else (jsonify(error='Sponsor not found'),404)
    except psycopg.Error:
        return jsonify(error='Sponsor update unavailable.'),503


@app.get('/api/picks/auto-ticket')
@premium_required
def auto_pick_ticket():
    """Build an optional, unplaced research slip from current reviewed offers."""
    sport = request.args.get('sport', 'NBA').upper()
    bookmaker = request.args.get('bookmaker', today.DEFAULT_BOOK).lower()
    if sport not in today.SPORTS or bookmaker not in today.BOOKMAKERS:
        return jsonify(error='Choose a supported sport and platform.'), 400
    response = app.make_response(todays_predictions(sport, bookmaker))
    if response.status_code != 200:
        return response
    payload = response.get_json(silent=True) or {}
    candidates = [p for p in payload.get('picks', [])
                  if p.get('team_review', {}).get('approved') is True
                  and p.get('player') and p.get('stat') and p.get('line') is not None
                  and p.get('side') and p.get('line_updated_at')]
    # A platform-specific research board, not a 15-leg wager. Never invent missing lines.
    selected, seen = [], set()
    for pick in candidates:
        if str(pick.get('bookmaker', '')).lower() not in (bookmaker, str(today.BOOKMAKERS[bookmaker]).lower()):
            continue
        key = (str(pick['player']).casefold(), str(pick['stat']).casefold(), str(pick.get('event_id')))
        if key in seen:
            continue
        selected.append({field: pick.get(field) for field in
                         ('player','sport','stat','line','side','bookmaker','matchup',
                          'event_id','starts_at','line_updated_at','reason')})
        seen.add(key)
        if len(selected) >= 15:
            break
    count = len(selected)
    return jsonify(ticket=selected, count=count, requested=15, platform=bookmaker,
                   status='research_only' if count else 'no_approved_picks', placed=False,
                   note=(f'{count} of 15 reviewed {today.BOOKMAKERS[bookmaker]} research picks available. '
                         'These are separate research selections, not a guaranteed winning or '
                         'platform-accepted 50-leg ticket. Verify each current line in the platform.'
                         if count else 'No current reviewed and approved picks for this platform. '
                         'No ticket was generated.'))

@app.post('/api/owner/scan/run')
@owner_required
def owner_manual_scan():
    """Owner-initiated read-only provider check; never publishes or wagers."""
    data = request.get_json(silent=True) or {}
    sport = str(data.get('sport', '')).upper()
    bookmaker = str(data.get('bookmaker', '')).lower()
    if sport not in ('NBA','NFL','MLB','NHL','WNBA') or bookmaker not in ('prizepicks','underdog','fanduel','draftkings','betmgm'):
        return jsonify(error='Choose a supported sport and platform.'), 400
    now = datetime.now(timezone.utc)
    schedule = {'windows': ['manual owner scan']}
    try:
        offers = today.offers(sport, now, bookmaker=bookmaker)
        eligible = []
        for offer in offers:
            start = today.timestamp(offer.get('starts_at'))
            updated = today.timestamp(offer.get('line_updated_at'))
            if not start or start - now <= timedelta(minutes=5) or not updated or updated > now + timedelta(minutes=2):
                continue
            max_age = 300 if bookmaker == 'prizepicks' else 900
            if 0 <= (now-updated).total_seconds() <= max_age:
                eligible.append(offer)
        _record_scan_event('manual_scanned', schedule, sport, bookmaker, len(eligible))
        return jsonify(status='scanned',sport=sport,bookmaker=bookmaker,
                       fresh_offers=len(eligible),published=0,wagers_placed=0,offers=[{key:offer.get(key) for key in ('player','stat','line','bookmaker','event_id','starts_at','line_updated_at')} for offer in eligible[:30]],note='Fresh provider offers are not automatically approved recommendations. Use Auto Pick to build a reviewed research ticket.')
    except (today.FeedError, ValueError, KeyError) as exc:
        _record_scan_event('feed_unavailable',schedule,sport,bookmaker,0,'Provider data unavailable')
        app.logger.warning('Manual scan unavailable: %s',exc)
        return jsonify(error='Provider data unavailable. Check platform connection and try again.'),503


@app.post('/api/scan/cron')
def scan_cron_trigger():
    """Authenticated, read-only external scheduler trigger; no wagers or pick publishing."""
    import hmac
    from scan_worker import policy
    configured = os.getenv('PIKBOT_SCAN_TOKEN', '')
    supplied = request.headers.get('X-PikBot-Scan-Token', '')
    if not configured or not supplied or not hmac.compare_digest(configured, supplied):
        return jsonify(error='Unauthorized'), 401
    now = datetime.now(timezone.utc)
    schedule = policy(now)
    if not schedule['sports']:
        _record_scan_event('idle', schedule)
        return jsonify(status='idle', schedule=schedule, scanned=0)
    # Rotate sport and provider to bound each HTTP request's API cost and latency.
    slot = int(now.timestamp() // 180)
    sport = schedule['sports'][slot % len(schedule['sports'])]
    books = ('prizepicks', 'underdog', 'draftkings', 'fanduel', 'betmgm')
    bookmaker = books[(slot // max(1, len(schedule['sports']))) % len(books)]
    try:
        offers = today.offers(sport, now, bookmaker=bookmaker)
        eligible = []
        for offer in offers:
            start = today.timestamp(offer.get('starts_at'))
            updated = today.timestamp(offer.get('line_updated_at'))
            if not start or start - now <= timedelta(minutes=5):
                continue
            if not updated or updated > now + timedelta(minutes=2):
                continue
            max_age = 300 if bookmaker == 'prizepicks' else 900
            if not 0 <= (now - updated).total_seconds() <= max_age:
                continue
            eligible.append(offer)
        _record_scan_event('scanned', schedule, sport, bookmaker, len(eligible))
        app.logger.info('Cron research scan: sport=%s book=%s eligible=%s', sport, bookmaker, len(eligible))
        return jsonify(status='scanned', sport=sport, bookmaker=bookmaker,
                       fresh_offers=len(eligible), schedule=schedule,
                       published=0, wagers_placed=0,
                       note='Read-only scan. No verified +EV or approved picks claimed.')
    except (today.FeedError, ValueError, KeyError) as exc:
        _record_scan_event('feed_unavailable', schedule, sport, bookmaker, 0, 'Provider data unavailable')
        app.logger.warning('Cron scan failed: sport=%s book=%s error=%s', sport, bookmaker, exc)
        return jsonify(status='feed_unavailable', sport=sport, bookmaker=bookmaker,
                       error='Provider data unavailable'), 503


@app.get('/api/scan/windows')
@owner_required
def scan_windows():
    """Eastern Time scan cadence and game-start lockout policy."""
    from zoneinfo import ZoneInfo
    now_et = datetime.now(ZoneInfo('America/New_York'))
    windows = [
        {'name':'Morning Sweep','start':'10:00','end':'11:30','days':'daily',
         'sports':['NBA','NHL','COLLEGE BASKETBALL','COLLEGE FOOTBALL']},
        {'name':'Afternoon Injury Wave','start':'16:30','end':'18:30','days':'daily',
         'sports':['NBA','NHL']},
        {'name':'Pre-Game Final Check','start':'18:45','end':'19:15','days':'daily',
         'sports':['NBA','NHL']},
        {'name':'Weekend Football','start':'11:30','end':'12:45','days':'weekend',
         'sports':['NFL','COLLEGE FOOTBALL']},
    ]
    minute = now_et.hour*60+now_et.minute
    weekend = now_et.weekday() in (5,6)
    for window in windows:
        sh,sm=map(int,window['start'].split(':'))
        eh,em=map(int,window['end'].split(':'))
        window['active_now']=(window['days']!='weekend' or weekend) and sh*60+sm<=minute<eh*60+em
    injury_peak = 16*60+30 <= minute < 19*60+15
    football_peak = weekend and 11*60+30 <= minute < 13*60
    active = [w['name'] for w in windows if w['active_now']]
    interval = 3 if injury_peak or football_peak else 5 if active else 20
    return jsonify(timezone='America/New_York',now=now_et.isoformat(),
                   windows=windows,active_windows=active,
                   recommended_poll_minutes=interval,
                   game_lockout_minutes=5,
                   automated=False,
                   note='Policy only: unattended polling, injury verification, and publishing are not yet enabled. Verify each live offer and its timestamp before use.')


@app.get('/nfl/props')
@premium_required
def nfl_market_reference():
    """Dated, sourced market references; never pass these off as model picks."""
    from flask import Response
    from zoneinfo import ZoneInfo
    from html import escape
    date = datetime.now(ZoneInfo('America/New_York')).date().isoformat()
    if date != '2026-11-12':
        return Response('<h2>These NFL market references have expired.</h2><p>Open the live NFL tab for current verified lines.</p>', mimetype='text/html')
    rows = [('Jayden Daniels','Passing yards','202.5'),('J.J. McCarthy','Passing yards','201.5'),('Cam Skattebo','Rushing yards','63.5'),('Rachaad White','Rushing yards','37.5'),('Malik Nabers','Receiving yards','67.5'),('Isaiah Likely','Receiving yards','48.5')]
    items = ''.join('<tr><td>'+escape(p)+'</td><td>'+escape(m)+'</td><td>'+escape(v)+'</td></tr>' for p,m,v in rows)
    # External research projections, not output from PikBot's unavailable NFL model.
    research = [('Jayden Daniels','Passing yards','202.5','MORE','228.5'),('Malik Nabers','Receiving yards','67.5','MORE','81.0'),('Isaiah Likely','Receiving yards','48.5','MORE','56.0')]
    research_rows = ''.join('<tr><td>'+escape(p)+'</td><td>'+escape(m)+'</td><td>'+escape(line)+'</td><td><b>'+escape(direction)+'</b></td><td>'+escape(proj)+'</td></tr>' for p,m,line,direction,proj in research)
    research_html = '<h2>NFL research picks — Nov 12 only</h2><p>Independent third-party projections compared against published PrizePicks lines. These are NOT PikBot algorithm predictions, are not validated by PikBot, and may change before kickoff. No guaranteed outcome.</p><table><tr><th>Player</th><th>Prop</th><th>Line</th><th>Research lean</th><th>External projection</th></tr>'+research_rows+'</table><p><a href="https://botsbuddha.com/props/public?date=2026-11-12&amp;sport=nfl">Research projection source</a></p>'

    html = '<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1"><title>NFL Market Watch | PikBot</title><style>body{font:16px system-ui;background:#081510;color:#ecffef;padding:18px;max-width:720px;margin:auto}a{color:#a5f6aa}td,th{padding:12px;border-bottom:1px solid #456}table{width:100%;text-align:left}small{color:#b4c8b9}</style><h1>NFL Market Watch</h1><p><b>Commanders @ Giants — Nov 12, 2026, 8:15 PM ET</b></p><p>Published PrizePicks projections for reference only. Not PikBot model picks or guaranteed current offers. Verify each line inside PrizePicks before using it.</p><table><tr><th>Player</th><th>Stat</th><th>Line</th></tr>'+items+'</table>'+research_html+'<p><a href="https://www.prizepicks.com/sport/nfl?from=1&week=10">Source: PrizePicks NFL projections</a></p><small>Snapshot captured Nov 12, 2026. This page expires after today. No direction, probability, or model approval is implied.</small><p><a href="/">Back to PikBot</a></p>'
    return Response(html, mimetype='text/html')


@app.get('/health')
def health():return jsonify(status='ok')
@app.get('/api/sportsdata-test')
@owner_required
def sportsdata_test():
    return jsonify(test_connection())
@app.get('/api/live-props-status')
@owner_required
def live_props_status():
    # Configuration is not evidence that a provider has passed a live test.
    configured = {
        'NBA': bool(os.getenv('DUNKAPI_API_KEY') or os.getenv('DUNKAPI_KEY') or os.getenv('BALLDONTLIE_API_KEY')),
        'WNBA': bool(os.getenv('DUNKAPI_API_KEY') or os.getenv('DUNKAPI_KEY')),
        'NFL': True,
        'NHL': bool(os.getenv('PUCKAPI_API_KEY')),
        'MLB': bool(os.getenv('FASTBALLAPI_API_KEY')),
        'COLLEGE BASKETBALL': bool(os.getenv('COLLEGE_DATA_API_KEY')),
        'COLLEGE FOOTBALL': bool(os.getenv('COLLEGE_DATA_API_KEY')),
    }
    return jsonify(
        odds_configured=bool(os.getenv('ODDS_API_KEY')),
        history_configured=configured,
        verified=False,
        reason='Configuration only. Current lines and matching recent player history must be verified per matchup.',
    )

if __name__=='__main__':app.run(host='0.0.0.0',port=int(__import__('os').environ.get('PORT',5000)),debug=False)


