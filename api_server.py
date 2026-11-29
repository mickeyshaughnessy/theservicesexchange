"""
The RSE API Server
------------------
Main entry point for The RSE (Robot Services Exchange) Protocol API.
Handles HTTP requests, authentication, and routing to business logic.
"""

import flask
import hmac
import hashlib
import json
import time
import uuid
import logging
from functools import wraps
from flask_cors import CORS
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address

import config
import hashlib
from handlers import (
    register_user,
    login_user,
    submit_bid,
    parse_service_request,
    cancel_bid,
    update_bid,
    grab_job,
    reject_job,
    job_ping,
    deliver_job,
    request_info,
    provide_info,
    cancel_job,
    report_payment_issue,
    resolve_payment_issue,
    respond_dispute,
    get_account_info,
    admin_list_seats,
    admin_get_seat,
    admin_export_seats,
    admin_assign_seat,
    issue_seat,
    admin_transfer_seat,
    admin_set_seat_revoked,
    nearby_services,
    sign_job,
    get_my_bids,
    get_my_jobs,
    send_chat_message,
    post_bulletin,
    get_exchange_data,
    get_conversations,
    get_chat_history,
    send_reply,
    get_bulletin_feed,
    get_platform_stats,
    handle_get_feedback,
    handle_post_feedback,
    handle_reply_feedback,
    handle_get_financing_partners,
    handle_submit_financing,
    handle_submit_hiring_application,
    handle_list_hiring_applications,
    handle_update_hiring_application,
    handle_admin_login,
    handle_admin_overview,
    get_profile,
    update_profile,
    get_or_create_profile_slug,
    get_public_profile,
    get_public_profile_by_username,
    search_public_users,
    get_friends_enriched,
    upload_avatar,
    follow_user,
    unfollow_user,
    get_follow_lists,
    get_request_history,
    add_robot_owned,
    remove_robot_owned,
    create_subscription,
    cancel_subscription,
    list_auto_bids,
    create_auto_bid,
    update_auto_bid,
    process_auto_bids_for_user,
    create_bid_request,
    set_contact_discovery,
    get_contact_discovery,
    match_contacts,
    handle_get_cosmetics_catalog,
    handle_purchase_cosmetic,
    equip_cosmetic,
    admin_adjust_credits,
    invite_job_party,
    respond_job_party,
    get_job_party,
    create_campaign,
    get_campaigns,
    get_campaign_detail,
    commit_to_campaign,
    respond_campaign_commitment,
    get_my_campaigns,
    submit_endorsement,
    get_user_endorsements,
    get_leaderboard,
    file_dispute,
    admin_list_disputes,
    admin_resolve_dispute,
    create_agent,
    list_agents,
    revoke_agent,
    rotate_agent,
    AGENT_ROUTE_SCOPES,
    get_job_channel,
    post_job_channel_message,
    get_job_channel_messages,
    mark_job_channel_read,
    mark_chat_read,
    get_activity_me,
    get_activity_for_job,
    get_portfolio,
    get_portfolio_by_seat,
    export_history,
    export_job_proof,
    invite_campaign_sponsor,
    respond_campaign_sponsor,
    get_campaign_sponsors,
    get_cap_table_investors,
    analyze_cap_table_synergy,
)
from utils import get_token_username, get_agent_token_record
import analytics as analytics_mod

# Configure logging
logging.basicConfig(level=config.LOG_LEVEL)
logger = logging.getLogger(__name__)

app = flask.Flask(__name__)
CORS(app, resources={r"/*": {"origins": "*"}})

# Rate limiting configuration
limiter = Limiter(
    app=app,
    key_func=get_remote_address,
    default_limits=["1000 per hour", "60 per minute"],
    storage_uri="memory://"
)

# Per-endpoint overrides applied via decorator
_CHAT_LIMIT = "120 per minute"
_STRICT_LIMIT = "20 per minute"

# Performance tracking
request_metrics = {
    'total_requests': 0,
    'endpoint_timings': {},
    'errors': 0,
    'load_test_requests': 0
}

@app.before_request
def log_request():
    """Log incoming requests and track metrics."""
    flask.g.request_id = str(uuid.uuid4())[:8]
    flask.g.start_time = time.time()
    
    # Check if this is a load testing request
    is_load_test = flask.request.headers.get('X-Load-Test') == 'LOAD_TESTING'
    flask.g.is_load_test = is_load_test
    
    if is_load_test:
        request_metrics['load_test_requests'] += 1
    
    request_metrics['total_requests'] += 1
    
    log_prefix = f"[LOAD_TEST:{flask.g.request_id}]" if is_load_test else f"[{flask.g.request_id}]"
    logger.info(f"{log_prefix} {flask.request.method} {flask.request.path}")

@app.after_request
def log_response(response):
    """Log response and update metrics."""
    duration = time.time() - flask.g.start_time
    endpoint = flask.request.endpoint or flask.request.path
    
    # Track endpoint timings
    if endpoint not in request_metrics['endpoint_timings']:
        request_metrics['endpoint_timings'][endpoint] = {
            'count': 0,
            'total_time': 0,
            'min_time': float('inf'),
            'max_time': 0,
            'errors': 0
        }
    
    metrics = request_metrics['endpoint_timings'][endpoint]
    metrics['count'] += 1
    metrics['total_time'] += duration
    metrics['min_time'] = min(metrics['min_time'], duration)
    metrics['max_time'] = max(metrics['max_time'], duration)
    
    if response.status_code >= 400:
        metrics['errors'] += 1
        request_metrics['errors'] += 1

    try:
        analytics_mod.record_api(
            flask.request.method,
            flask.request.path,
            response.status_code,
            duration,
            load_test=bool(getattr(flask.g, 'is_load_test', False)),
        )
    except Exception:
        pass
    
    log_prefix = f"[LOAD_TEST:{flask.g.request_id}]" if flask.g.is_load_test else f"[{flask.g.request_id}]"
    logger.info(f"{log_prefix} Status: {response.status_code}, Duration: {duration:.3f}s")
    
    return response

def _match_agent_route(method: str, path: str):
    """Return allowed scopes for an agent on this route, or None if undeclared (default-deny)."""
    # Exact match first
    key = f"{method} {path}"
    if key in AGENT_ROUTE_SCOPES:
        return AGENT_ROUTE_SCOPES[key]
    # Wildcard segments: /jobs/<id>/party etc.
    for pattern, scopes in AGENT_ROUTE_SCOPES.items():
        p_method, p_path = pattern.split(' ', 1)
        if p_method != method:
            continue
        p_parts = p_path.strip('/').split('/')
        parts = path.strip('/').split('/')
        if len(p_parts) != len(parts):
            continue
        ok = True
        for a, b in zip(p_parts, parts):
            if a == '*':
                continue
            if a != b:
                ok = False
                break
        if ok:
            return scopes
    return None


def token_required(f):
    """Require valid user or agent bearer token. Agents are default-deny per AGENT_ROUTE_SCOPES."""
    @wraps(f)
    def decorated(*args, **kwargs):
        auth_header = flask.request.headers.get('Authorization') or ''
        if not auth_header.lower().startswith('bearer '):
            return flask.jsonify({'error': 'Token is missing'}), 401

        token = auth_header.split(None, 1)[1].strip()
        username = get_token_username(token)
        flask.g.actor = {
            'username': None,
            'agent_id': None,
            'robot_id': None,
            'scopes': None,
            'is_agent': False,
        }

        if username:
            flask.g.actor['username'] = username
        else:
            # Agent token path
            if not getattr(config, 'AGENT_TOKENS_ENABLED', True):
                return flask.jsonify({'error': 'Token is invalid or expired'}), 401
            token_hash = hashlib.sha256(token.encode()).hexdigest()
            rec = get_agent_token_record(token_hash)
            if not rec or rec.get('revoked'):
                return flask.jsonify({'error': 'Token is invalid or expired'}), 401
            if rec.get('expires_at') and rec['expires_at'] < time.time():
                return flask.jsonify({'error': 'Token is invalid or expired'}), 401
            username = rec['username']
            flask.g.actor.update({
                'username': username,
                'agent_id': rec.get('agent_id'),
                'robot_id': rec.get('robot_id'),
                'scopes': list(rec.get('scopes') or []),
                'is_agent': True,
            })
            # Default-deny: route must be in AGENT_ROUTE_SCOPES and scopes must intersect
            allowed = _match_agent_route(flask.request.method, flask.request.path)
            if allowed is None:
                return flask.jsonify({'error': 'Agent not permitted on this route'}), 403
            agent_scopes = set(flask.g.actor['scopes'] or [])
            if not agent_scopes.intersection(allowed):
                return flask.jsonify({'error': 'Insufficient agent scope'}), 403

        return f(username, *args, **kwargs)
    return decorated

# Stopgap shared-secret admin gate (no admin-role system exists yet)
_ADMIN_KEY = getattr(config, 'ADMIN_API_KEY', None) or 'tse-admin-9f1c7b2e'


def admin_user_required(f):
    """Allow X-Admin-Key or a bearer token for an ADMIN_DASHBOARD_USERS account (default: mickey)."""
    @wraps(f)
    def decorated(*args, **kwargs):
        key = flask.request.headers.get('X-Admin-Key', '')
        if key and hmac.compare_digest(key, _ADMIN_KEY):
            return f('mickey', *args, **kwargs)
        auth_header = flask.request.headers.get('Authorization') or ''
        if not auth_header.lower().startswith('bearer '):
            return flask.jsonify({'error': 'Token is missing'}), 401
        token = auth_header.split(None, 1)[1].strip()
        username = get_token_username(token)
        if not username:
            return flask.jsonify({'error': 'Token is invalid or expired'}), 401
        allowed = [u.lower() for u in getattr(config, 'ADMIN_DASHBOARD_USERS', ['mickey'])]
        if username.lower() not in allowed:
            return flask.jsonify({'error': 'Forbidden'}), 403
        return f(username, *args, **kwargs)
    return decorated

# -----------------------------------------------------------------------------
# System Endpoints
# -----------------------------------------------------------------------------

@app.route('/ping', methods=['GET'])
def ping():
    """Health check endpoint."""
    return flask.jsonify({"message": "The RSE API is operational"}), 200

@app.route('/health', methods=['GET'])
def health():
    """Detailed health check endpoint."""
    return flask.jsonify({
        "status": "healthy",
        "timestamp": int(time.time()),
        "service": "The RSE API",
        "version": "1.0.0"
    }), 200

@app.route('/metrics', methods=['GET'])
@limiter.exempt
def metrics():
    """Performance metrics endpoint."""
    endpoint_stats = {}
    for endpoint, data in request_metrics['endpoint_timings'].items():
        if data['count'] > 0:
            endpoint_stats[endpoint] = {
                'requests': data['count'],
                'avg_time': round(data['total_time'] / data['count'], 3),
                'min_time': round(data['min_time'], 3),
                'max_time': round(data['max_time'], 3),
                'errors': data['errors'],
                'error_rate': round(data['errors'] / data['count'] * 100, 2)
            }
    
    return flask.jsonify({
        "timestamp": int(time.time()),
        "total_requests": request_metrics['total_requests'],
        "load_test_requests": request_metrics['load_test_requests'],
        "total_errors": request_metrics['errors'],
        "endpoint_stats": endpoint_stats
    }), 200

@app.route('/', methods=['GET'])
def root():
    """Redirect to API documentation."""
    return flask.jsonify({
        "message": "The RSE API",
        "documentation": f"http://{config.API_HOST}:{config.API_PORT}/api_docs.html",
        "status": "operational"
    }), 200

@app.route('/api_docs.html')
def serve_docs():
    return flask.send_from_directory('.', 'api_docs.html')

@app.route('/openapi.yaml')
def serve_openapi_spec():
    return flask.send_from_directory('.', 'openapi.yaml', mimetype='text/yaml')

@app.route('/styles.css')
def serve_css():
    return flask.send_from_directory('.', 'styles.css')

@app.route('/script.js')
def serve_js():
    return flask.send_from_directory('.', 'script.js')

@app.route('/favicon.ico')
def favicon():
    return flask.send_from_directory('.', 'favicon.ico')

@app.route('/manifest.webmanifest')
def web_manifest():
    return flask.send_from_directory('.', 'manifest.webmanifest', mimetype='application/manifest+json')

@app.route('/sw.js')
def service_worker():
    resp = flask.send_from_directory('.', 'sw.js', mimetype='application/javascript')
    resp.headers['Service-Worker-Allowed'] = '/'
    return resp

@app.route('/icons/<path:filename>')
def icons(filename):
    return flask.send_from_directory('icons', filename)

# -----------------------------------------------------------------------------
# Authentication Endpoints
# -----------------------------------------------------------------------------

@app.route('/register', methods=['POST'])
@limiter.limit(_STRICT_LIMIT)
def register():
    response, status = register_user(flask.request.get_json() or {})
    return flask.jsonify(response), status

@app.route('/login', methods=['POST'])
@limiter.limit(_STRICT_LIMIT)
def login():
    response, status = login_user(flask.request.get_json() or {})
    return flask.jsonify(response), status

@app.route('/account', methods=['GET'])
@token_required
def account(current_user):
    response, status = get_account_info({'username': current_user})
    return flask.jsonify(response), status

@app.route('/seats/issue', methods=['POST'])
@token_required
@limiter.limit(_STRICT_LIMIT)
def handle_issue_seat(current_user):
    response, status = issue_seat(current_user)
    return flask.jsonify(response), status

@app.route('/admin/seats', methods=['GET'])
@admin_user_required
def handle_admin_list_seats(_admin_user):
    owner = flask.request.args.get('owner')
    try:
        limit = int(flask.request.args.get('limit', 200))
    except (TypeError, ValueError):
        limit = 200
    response, status = admin_list_seats(owner=owner, limit=limit)
    return flask.jsonify(response), status


@app.route('/admin/seats/export', methods=['GET'])
@admin_user_required
def handle_admin_export_seats(_admin_user):
    owner = flask.request.args.get('owner') or ''
    response, status = admin_export_seats(owner)
    return flask.jsonify(response), status


@app.route('/admin/seats/<int:seat_id>', methods=['GET'])
@admin_user_required
def handle_admin_get_seat(_admin_user, seat_id):
    response, status = admin_get_seat(seat_id)
    return flask.jsonify(response), status

@app.route('/admin/seats/assign', methods=['POST'])
@admin_user_required
def handle_admin_assign_seat(admin_user):
    data = flask.request.get_json() or {}
    response, status = admin_assign_seat(data, admin=admin_user)
    return flask.jsonify(response), status

@app.route('/admin/seats/transfer', methods=['POST'])
@admin_user_required
def handle_admin_transfer_seat(admin_user):
    data = flask.request.get_json() or {}
    response, status = admin_transfer_seat(data, admin=admin_user)
    return flask.jsonify(response), status

@app.route('/admin/seats/revoke', methods=['POST'])
@admin_user_required
def handle_admin_revoke_seat(admin_user):
    data = flask.request.get_json() or {}
    response, status = admin_set_seat_revoked(data, True, admin=admin_user)
    return flask.jsonify(response), status

@app.route('/admin/seats/unrevoke', methods=['POST'])
@admin_user_required
def handle_admin_unrevoke_seat(admin_user):
    data = flask.request.get_json() or {}
    response, status = admin_set_seat_revoked(data, False, admin=admin_user)
    return flask.jsonify(response), status

# -----------------------------------------------------------------------------
# Agent tokens (robot / operator scoped auth)
# -----------------------------------------------------------------------------

@app.route('/agents', methods=['POST'])
@token_required
@limiter.limit(_STRICT_LIMIT)
def handle_create_agent(current_user):
    data = flask.request.get_json() or {}
    data['username'] = current_user
    response, status = create_agent(data)
    return flask.jsonify(response), status

@app.route('/agents', methods=['GET'])
@token_required
def handle_list_agents(current_user):
    response, status = list_agents({'username': current_user})
    return flask.jsonify(response), status

@app.route('/agents/<agent_id>', methods=['DELETE'])
@token_required
def handle_revoke_agent(current_user, agent_id):
    response, status = revoke_agent({'username': current_user, 'agent_id': agent_id})
    return flask.jsonify(response), status

@app.route('/agents/<agent_id>/rotate', methods=['POST'])
@token_required
@limiter.limit(_STRICT_LIMIT)
def handle_rotate_agent(current_user, agent_id):
    response, status = rotate_agent({'username': current_user, 'agent_id': agent_id})
    return flask.jsonify(response), status

# -----------------------------------------------------------------------------
# User Data Endpoints
# -----------------------------------------------------------------------------

@app.route('/my_bids', methods=['GET'])
@token_required
def my_bids(current_user):
    response, status = get_my_bids({'username': current_user})
    return flask.jsonify(response), status

@app.route('/my_jobs', methods=['GET'])
@token_required
def my_jobs(current_user):
    response, status = get_my_jobs({'username': current_user})
    return flask.jsonify(response), status

# -----------------------------------------------------------------------------
# Marketplace Endpoints
# -----------------------------------------------------------------------------

@app.route('/parse_service_request', methods=['POST'])
@limiter.limit(_STRICT_LIMIT)
def handle_parse_service_request():
    """Public (rate-limited): free-text description → bid field defaults via LLM/heuristics."""
    data = flask.request.get_json() or {}
    response, status = parse_service_request(data)
    return flask.jsonify(response), status

@app.route('/bid', methods=['POST'])
@token_required
@limiter.limit(_STRICT_LIMIT)
def handle_bid(current_user):
    """
    Canonical bid endpoint. Supports one-shot open requests and recurring
    subscription / autobids (recurring=true + cadence). Time-bound spending
    limits apply to recurring subscription bids. Optional payment integrations
    (Stripe, XMoney, PayPal) may be attached; live charge only when
    provider config keys are present.
    """
    data = flask.request.get_json() or {}
    data['username'] = current_user
    response, status = create_bid_request(data)
    return flask.jsonify(response), status

@app.route('/submit_bid', methods=['POST'])
@token_required
def make_bid(current_user):
    """Legacy one-shot bid alias. Prefer POST /bid (supports recurring autobids)."""
    data = flask.request.get_json() or {}
    data['username'] = current_user
    # One-shot only: strip recurring flags so autobidding is only on /bid
    data.pop('recurring', None)
    data.pop('subscription', None)
    data.pop('auto_bid', None)
    if data.get('kind') in ('subscription', 'subscription_bid', 'recurring'):
        data['kind'] = 'bid'
    response, status = submit_bid(data)
    return flask.jsonify(response), status

@app.route('/cancel_bid', methods=['POST'])
@token_required
def handle_cancel_bid(current_user):
    data = flask.request.get_json() or {}
    data['username'] = current_user
    response, status = cancel_bid(data)
    return flask.jsonify(response), status

@app.route('/update_bid', methods=['POST'])
@token_required
def handle_update_bid(current_user):
    data = flask.request.get_json() or {}
    data['username'] = current_user
    response, status = update_bid(data)
    return flask.jsonify(response), status

@app.route('/grab_job', methods=['POST'])
@token_required
def handle_grab_job(current_user):
    data = flask.request.get_json() or {}
    data['username'] = current_user
    response, status = grab_job(data)
    return flask.jsonify(response), status

@app.route('/reject_job', methods=['POST'])
@token_required
def handle_reject_job(current_user):
    data = flask.request.get_json() or {}
    data['username'] = current_user
    response, status = reject_job(data)
    return flask.jsonify(response), status

def _job_route(handler, current_user):
    data = flask.request.get_json(silent=True) or {}
    data['username'] = current_user
    response, status = handler(data)
    return flask.jsonify(response), status

# Job lifecycle (docs/job_lifecycle_plan.md). The exchange never moves money.

@app.route('/job_ping', methods=['POST'])
@token_required
def handle_job_ping(current_user):
    return _job_route(job_ping, current_user)

@app.route('/deliver_job', methods=['POST'])
@app.route('/deliver', methods=['POST'])
@token_required
def handle_deliver_job(current_user):
    return _job_route(deliver_job, current_user)

@app.route('/request_info', methods=['POST'])
@token_required
def handle_request_info(current_user):
    return _job_route(request_info, current_user)

@app.route('/provide_info', methods=['POST'])
@token_required
def handle_provide_info(current_user):
    return _job_route(provide_info, current_user)

@app.route('/cancel_job', methods=['POST'])
@token_required
def handle_cancel_job(current_user):
    return _job_route(cancel_job, current_user)

@app.route('/payment_issue', methods=['POST'])
@token_required
def handle_payment_issue(current_user):
    return _job_route(report_payment_issue, current_user)

@app.route('/payment_issue/resolve', methods=['POST'])
@token_required
def handle_payment_issue_resolve(current_user):
    return _job_route(resolve_payment_issue, current_user)

@app.route('/sign_job', methods=['POST'])
@token_required
def handle_sign_job(current_user):
    data = flask.request.get_json() or {}
    data['username'] = current_user
    response, status = sign_job(data)
    return flask.jsonify(response), status

# -----------------------------------------------------------------------------
# Job Party Endpoints (ad-hoc per-job coalitions)
# -----------------------------------------------------------------------------

@app.route('/jobs/<job_id>/party/invite', methods=['POST'])
@token_required
def handle_invite_job_party(current_user, job_id):
    data = flask.request.get_json() or {}
    data['username'] = current_user
    data['job_id'] = job_id
    response, status = invite_job_party(data)
    return flask.jsonify(response), status

@app.route('/jobs/<job_id>/party/respond', methods=['POST'])
@token_required
def handle_respond_job_party(current_user, job_id):
    data = flask.request.get_json() or {}
    data['username'] = current_user
    data['job_id'] = job_id
    response, status = respond_job_party(data)
    return flask.jsonify(response), status

@app.route('/jobs/<job_id>/party', methods=['GET'])
@token_required
def handle_get_job_party(current_user, job_id):
    response, status = get_job_party({'username': current_user, 'job_id': job_id})
    return flask.jsonify(response), status

@app.route('/jobs/<job_id>/dispute', methods=['POST'])
@token_required
def handle_file_dispute(current_user, job_id):
    data = flask.request.get_json() or {}
    data['username'] = current_user
    data['job_id'] = job_id
    response, status = file_dispute(data)
    return flask.jsonify(response), status

@app.route('/jobs/<job_id>/dispute/respond', methods=['POST'])
@token_required
def handle_respond_dispute(current_user, job_id):
    data = flask.request.get_json(silent=True) or {}
    data['username'] = current_user
    data['job_id'] = job_id
    response, status = respond_dispute(data)
    return flask.jsonify(response), status

# -----------------------------------------------------------------------------
# Job channels (Stage B)
# -----------------------------------------------------------------------------

@app.route('/jobs/<job_id>/channel', methods=['GET'])
@token_required
def handle_get_job_channel(current_user, job_id):
    response, status = get_job_channel({'username': current_user, 'job_id': job_id})
    return flask.jsonify(response), status

@app.route('/jobs/<job_id>/messages', methods=['GET'])
@token_required
def handle_get_job_channel_messages(current_user, job_id):
    data = {
        'username': current_user,
        'job_id': job_id,
        'since_ts': flask.request.args.get('since_ts'),
        'after_id': flask.request.args.get('after_id'),
        'limit': flask.request.args.get('limit', 50),
    }
    response, status = get_job_channel_messages(data)
    return flask.jsonify(response), status

@app.route('/jobs/<job_id>/messages', methods=['POST'])
@token_required
@limiter.limit(_CHAT_LIMIT)
def handle_post_job_channel_message(current_user, job_id):
    data = flask.request.get_json() or {}
    data['username'] = current_user
    data['job_id'] = job_id
    response, status = post_job_channel_message(data)
    return flask.jsonify(response), status

@app.route('/jobs/<job_id>/messages/read', methods=['POST'])
@token_required
def handle_mark_job_channel_read(current_user, job_id):
    data = flask.request.get_json() or {}
    data['username'] = current_user
    data['job_id'] = job_id
    response, status = mark_job_channel_read(data)
    return flask.jsonify(response), status

@app.route('/chat/read', methods=['POST'])
@token_required
def handle_mark_chat_read(current_user):
    data = flask.request.get_json() or {}
    data['username'] = current_user
    response, status = mark_chat_read(data)
    return flask.jsonify(response), status

# -----------------------------------------------------------------------------
# Activity, portfolio, export (Stage C)
# -----------------------------------------------------------------------------

@app.route('/activity/me', methods=['GET'])
@token_required
def handle_activity_me(current_user):
    data = {
        'username': current_user,
        'limit': flask.request.args.get('limit', 50),
        'since': flask.request.args.get('since'),
    }
    response, status = get_activity_me(data)
    return flask.jsonify(response), status

@app.route('/activity/jobs/<job_id>', methods=['GET'])
@token_required
def handle_activity_job(current_user, job_id):
    data = {
        'username': current_user,
        'job_id': job_id,
        'limit': flask.request.args.get('limit', 50),
    }
    response, status = get_activity_for_job(data)
    return flask.jsonify(response), status

@app.route('/portfolio/<username>', methods=['GET'])
def handle_portfolio(username):
    """Public portfolio by username."""
    viewer = None
    auth = flask.request.headers.get('Authorization') or ''
    if auth.lower().startswith('bearer '):
        # optional auth — not required
        pass
    response, status = get_portfolio({'target_username': username, 'viewer': viewer})
    return flask.jsonify(response), status

@app.route('/portfolio/seat/<int:token_id>', methods=['GET'])
def handle_portfolio_seat(token_id):
    response, status = get_portfolio_by_seat({'token_id': token_id})
    return flask.jsonify(response), status

@app.route('/export/history', methods=['GET'])
@token_required
def handle_export_history(current_user):
    response, status = export_history({'username': current_user})
    return flask.jsonify(response), status

@app.route('/export/proof/<job_id>', methods=['GET'])
@token_required
def handle_export_proof(current_user, job_id):
    response, status = export_job_proof({'username': current_user, 'job_id': job_id})
    return flask.jsonify(response), status

# -----------------------------------------------------------------------------
# Campaign Endpoints (multi-unit demand-side initiatives)
# -----------------------------------------------------------------------------

@app.route('/campaigns', methods=['POST'])
@token_required
def handle_create_campaign(current_user):
    data = flask.request.get_json() or {}
    data['username'] = current_user
    response, status = create_campaign(data)
    return flask.jsonify(response), status

@app.route('/campaigns', methods=['GET'])
def handle_get_campaigns():
    """Public endpoint listing open campaigns."""
    try:
        data = {
            'category': flask.request.args.get('category'),
            'location': flask.request.args.get('location'),
            'limit': int(flask.request.args.get('limit', 50)),
        }
        response, status = get_campaigns(data)
        return flask.jsonify(response), status
    except ValueError:
        return flask.jsonify({"error": "Invalid parameters"}), 400

@app.route('/campaigns/<campaign_id>', methods=['GET'])
def handle_get_campaign_detail(campaign_id):
    """Public endpoint for full campaign detail, including commitments."""
    response, status = get_campaign_detail({'campaign_id': campaign_id})
    return flask.jsonify(response), status

@app.route('/campaigns/<campaign_id>/commit', methods=['POST'])
@token_required
def handle_commit_to_campaign(current_user, campaign_id):
    data = flask.request.get_json() or {}
    data['username'] = current_user
    data['campaign_id'] = campaign_id
    response, status = commit_to_campaign(data)
    return flask.jsonify(response), status

@app.route('/campaigns/<campaign_id>/sponsors', methods=['GET'])
def handle_get_campaign_sponsors(campaign_id):
    response, status = get_campaign_sponsors({'campaign_id': campaign_id})
    return flask.jsonify(response), status

@app.route('/campaigns/<campaign_id>/sponsors/invite', methods=['POST'])
@token_required
def handle_invite_campaign_sponsor(current_user, campaign_id):
    data = flask.request.get_json() or {}
    data['username'] = current_user
    data['campaign_id'] = campaign_id
    response, status = invite_campaign_sponsor(data)
    return flask.jsonify(response), status

@app.route('/campaigns/<campaign_id>/sponsors/respond', methods=['POST'])
@token_required
def handle_respond_campaign_sponsor(current_user, campaign_id):
    data = flask.request.get_json() or {}
    data['username'] = current_user
    data['campaign_id'] = campaign_id
    response, status = respond_campaign_sponsor(data)
    return flask.jsonify(response), status

@app.route('/campaigns/<campaign_id>/commitments/<commitment_id>/accept', methods=['POST'])
@token_required
def handle_accept_campaign_commitment(current_user, campaign_id, commitment_id):
    data = {'username': current_user, 'action': 'accept'}
    response, status = respond_campaign_commitment(campaign_id, commitment_id, data)
    return flask.jsonify(response), status

@app.route('/campaigns/<campaign_id>/commitments/<commitment_id>/reject', methods=['POST'])
@token_required
def handle_reject_campaign_commitment(current_user, campaign_id, commitment_id):
    data = {'username': current_user, 'action': 'reject'}
    response, status = respond_campaign_commitment(campaign_id, commitment_id, data)
    return flask.jsonify(response), status

@app.route('/my_campaigns', methods=['GET'])
@token_required
def handle_get_my_campaigns(current_user):
    response, status = get_my_campaigns({'username': current_user})
    return flask.jsonify(response), status

# -----------------------------------------------------------------------------
# Endorsement & Leaderboard Endpoints
# -----------------------------------------------------------------------------

@app.route('/endorsements', methods=['POST'])
@token_required
@limiter.limit(_STRICT_LIMIT)
def handle_submit_endorsement(current_user):
    data = flask.request.get_json() or {}
    data['username'] = current_user
    response, status = submit_endorsement(data)
    return flask.jsonify(response), status

@app.route('/endorsements/<username>', methods=['GET'])
def handle_get_user_endorsements(username):
    """Public endpoint listing endorsements a user has received."""
    response, status = get_user_endorsements(username)
    return flask.jsonify(response), status

@app.route('/leaderboard', methods=['GET'])
def handle_leaderboard():
    """Public endpoint for the reputation/campaign/collaboration leaderboards."""
    response, status = get_leaderboard()
    return flask.jsonify(response), status

# -----------------------------------------------------------------------------
# Public Endpoints
# -----------------------------------------------------------------------------

@app.route('/nearby', methods=['POST'])
def nearby():
    """Public endpoint for nearby services."""
    data = flask.request.get_json() or {}
    response, status = nearby_services(data)
    return flask.jsonify(response), status

@app.route('/exchange_data', methods=['GET'])
def exchange_data():
    """Public endpoint for exchange data."""
    try:
        data = {
            'category': flask.request.args.get('category'),
            'location': flask.request.args.get('location'),
            'limit': int(flask.request.args.get('limit', 50)),
            'include_completed': flask.request.args.get('include_completed', 'false').lower() == 'true'
        }
        response, status = get_exchange_data(data)
        return flask.jsonify(response), status
    except ValueError:
        return flask.jsonify({"error": "Invalid parameters"}), 400

@app.route('/stats', methods=['GET'])
def stats():
    """Public endpoint for platform statistics."""
    response, status = get_platform_stats()
    return flask.jsonify(response), status

# -----------------------------------------------------------------------------
# Communication Endpoints
# -----------------------------------------------------------------------------

@app.route('/chat', methods=['POST'])
@token_required
@limiter.limit(_CHAT_LIMIT)
def chat(current_user):
    data = flask.request.get_json() or {}
    data['username'] = current_user
    response, status = send_chat_message(data)
    return flask.jsonify(response), status

@app.route('/chat/conversations', methods=['GET'])
@token_required
@limiter.limit(_CHAT_LIMIT)
def chat_conversations(current_user):
    data = {
        'username': current_user,
        'job_id': flask.request.args.get('job_id'),
    }
    response, status = get_conversations(data)
    return flask.jsonify(response), status

@app.route('/chat/messages', methods=['POST'])
@token_required
@limiter.limit(_CHAT_LIMIT)
def chat_messages(current_user):
    data = flask.request.get_json() or {}
    data['username'] = current_user
    response, status = get_chat_history(data)
    return flask.jsonify(response), status

@app.route('/chat/reply', methods=['POST'])
@token_required
@limiter.limit(_CHAT_LIMIT)
def chat_reply(current_user):
    data = flask.request.get_json() or {}
    data['username'] = current_user
    response, status = send_reply(data)
    return flask.jsonify(response), status

@app.route('/bulletin', methods=['POST'])
@token_required
def bulletin(current_user):
    data = flask.request.get_json() or {}
    data['username'] = current_user
    response, status = post_bulletin(data)
    return flask.jsonify(response), status

@app.route('/bulletin/feed', methods=['GET'])
@token_required
def bulletin_feed(current_user):
    data = {'username': current_user}
    response, status = get_bulletin_feed(data)
    return flask.jsonify(response), status

# -----------------------------------------------------------------------------
# Feedback Endpoints (no auth required)
# -----------------------------------------------------------------------------

@app.route('/feedback', methods=['GET'])
def get_feedback_posts():
    """Public endpoint to retrieve all feedback posts."""
    response, status = handle_get_feedback()
    return flask.jsonify(response), status

@app.route('/feedback', methods=['POST'])
@limiter.limit(_STRICT_LIMIT)
def post_feedback_post():
    """Public endpoint to submit feedback. No login required."""
    data = flask.request.get_json() or {}
    response, status = handle_post_feedback(data)
    return flask.jsonify(response), status

@app.route('/feedback/<post_id>/reply', methods=['POST'])
@limiter.limit(_STRICT_LIMIT)
def reply_feedback_post(post_id):
    """Public endpoint to reply to a feedback post. No login required."""
    data = flask.request.get_json() or {}
    response, status = handle_reply_feedback(post_id, data)
    return flask.jsonify(response), status

# -----------------------------------------------------------------------------
# Financing Endpoints (no auth required; partner integrations stubbed)
# -----------------------------------------------------------------------------

@app.route('/financing/partners', methods=['GET'])
def financing_partners():
    """Public endpoint listing robot financing partners."""
    response, status = handle_get_financing_partners()
    return flask.jsonify(response), status

@app.route('/financing/apply', methods=['POST'])
@limiter.limit(_STRICT_LIMIT)
def financing_apply():
    """Public endpoint to submit a robot financing application."""
    data = flask.request.get_json() or {}
    response, status = handle_submit_financing(data)
    return flask.jsonify(response), status


@app.route('/hiring/apply', methods=['POST'])
@limiter.limit(_STRICT_LIMIT)
def hiring_apply():
    """Public join form. Stores JSON on DigitalOcean Spaces."""
    data = flask.request.get_json() or {}
    response, status = handle_submit_hiring_application(data)
    return flask.jsonify(response), status


@app.route('/track', methods=['POST'])
@limiter.limit("120 per minute")
def track_event():
    """Public page-view / click beacon. Body is JSON (or text/plain JSON for sendBeacon)."""
    data = flask.request.get_json(silent=True)
    if not isinstance(data, dict):
        try:
            data = json.loads(flask.request.get_data(as_text=True) or "{}")
        except Exception:
            data = {}
    if not isinstance(data, dict):
        return flask.jsonify({"ok": True}), 204
    event = (data.get("event") or "event")[:64]
    path = (data.get("path") or "/")[:240]
    href = (data.get("href") or "")[:240]
    label = (data.get("label") or "")[:120]
    try:
        analytics_mod.record_traffic(event, path, href=href, label=label)
    except Exception:
        pass
    return flask.jsonify({"ok": True}), 204


@app.route('/admin/login', methods=['POST'])
@limiter.limit(_STRICT_LIMIT)
def admin_login():
    data = flask.request.get_json() or {}
    response, status = handle_admin_login(data)
    return flask.jsonify(response), status


@app.route('/admin/overview', methods=['GET'])
@admin_user_required
def admin_overview(current_user):
    response, status = handle_admin_overview()
    return flask.jsonify(response), status


@app.route('/admin/hiring', methods=['GET'])
@admin_user_required
def admin_hiring(current_user):
    """List hiring applications."""
    response, status = handle_list_hiring_applications()
    return flask.jsonify(response), status


@app.route('/admin/hiring/<app_id>', methods=['POST'])
@admin_user_required
def admin_hiring_update(current_user, app_id):
    data = flask.request.get_json() or {}
    response, status = handle_update_hiring_application(app_id, data)
    return flask.jsonify(response), status


# -----------------------------------------------------------------------------
# Investor cap table explorer (illustrative; public, rate-limited)
# -----------------------------------------------------------------------------

@app.route('/investors/cap_table', methods=['GET'])
def investors_cap_table_menu():
    """Public menu of potential non-overlapping illustrative investors for scenario planning."""
    response, status = get_cap_table_investors()
    return flask.jsonify(response), status

@app.route('/investors/cap_table_synergy', methods=['POST'])
@limiter.limit(_STRICT_LIMIT)
def investors_cap_table_synergy():
    """
    Public (rate-limited): given selected cap-table participants (1–30), explore synergies
    and recommend equity breakdown + valuation under conservative / base / aggressive cases.
    LLM when configured; heuristic fallback otherwise.
    """
    data = flask.request.get_json() or {}
    response, status = analyze_cap_table_synergy(data)
    return flask.jsonify(response), status

# -----------------------------------------------------------------------------
# Profile Endpoints
# -----------------------------------------------------------------------------

@app.route('/profile', methods=['GET'])
@token_required
def profile(current_user):
    response, status = get_profile({'username': current_user})
    return flask.jsonify(response), status

@app.route('/profile', methods=['POST'])
@token_required
def handle_update_profile(current_user):
    data = flask.request.get_json() or {}
    data['username'] = current_user
    response, status = update_profile(data)
    return flask.jsonify(response), status

@app.route('/profile/share_link', methods=['GET'])
@token_required
def profile_share_link(current_user):
    response, status = get_or_create_profile_slug({'username': current_user})
    return flask.jsonify(response), status

@app.route('/profile/public/<slug>', methods=['GET'])
@limiter.limit(_STRICT_LIMIT)
def profile_public(slug):
    """Public, unauthenticated profile lookup by opaque share slug. Rate-limited to slow down slug enumeration."""
    response, status = get_public_profile({'slug': slug})
    return flask.jsonify(response), status


@app.route('/profile/u/<username>', methods=['GET'])
@limiter.limit(_STRICT_LIMIT)
def profile_public_by_username(username):
    """
    Public profile by username when username_public is true (default).
    Returns 404 if the user opted out or does not exist (no existence leak).
    """
    response, status = get_public_profile_by_username({'username': username})
    return flask.jsonify(response), status


@app.route('/profile/avatar', methods=['POST'])
@token_required
@limiter.limit(_STRICT_LIMIT)
def profile_avatar(current_user):
    file = flask.request.files.get('avatar')
    if not file:
        return flask.jsonify({"error": "No file uploaded"}), 400
    response, status = upload_avatar({'username': current_user, 'file_bytes': file.read()})
    return flask.jsonify(response), status

# -----------------------------------------------------------------------------
# People directory + friends (follow graph)
# -----------------------------------------------------------------------------

@app.route('/users', methods=['GET'])
@token_required
@limiter.limit(_STRICT_LIMIT)
def users_directory(current_user):
    """
    Search public usernames on the exchange.
    Query: ?q= partial match on username or display_name · ?limit=1..50
    """
    data = {
        'q': flask.request.args.get('q') or flask.request.args.get('query') or '',
        'limit': flask.request.args.get('limit', 30),
        'viewer': current_user,
    }
    response, status = search_public_users(data)
    return flask.jsonify(response), status


@app.route('/friends', methods=['GET'])
@token_required
def friends_list(current_user):
    """Enriched following/followers cards (friends = people you follow)."""
    response, status = get_friends_enriched({'username': current_user})
    return flask.jsonify(response), status


@app.route('/follow', methods=['POST'])
@token_required
def handle_follow(current_user):
    data = flask.request.get_json() or {}
    data['username'] = current_user
    response, status = follow_user(data)
    return flask.jsonify(response), status

@app.route('/unfollow', methods=['POST'])
@token_required
def handle_unfollow(current_user):
    data = flask.request.get_json() or {}
    data['username'] = current_user
    response, status = unfollow_user(data)
    return flask.jsonify(response), status

@app.route('/follows', methods=['GET'])
@token_required
def handle_get_follows(current_user):
    # Prefer enriched cards when client asks ?enriched=1
    if (flask.request.args.get('enriched') or '').lower() in ('1', 'true', 'yes'):
        response, status = get_friends_enriched({'username': current_user})
    else:
        response, status = get_follow_lists({'username': current_user})
    return flask.jsonify(response), status

# -----------------------------------------------------------------------------
# Request History / Robots Owned / Subscriptions
# -----------------------------------------------------------------------------

@app.route('/request_history', methods=['GET'])
@token_required
def request_history(current_user):
    response, status = get_request_history({'username': current_user})
    return flask.jsonify(response), status

@app.route('/robots_owned', methods=['POST'])
@token_required
def handle_add_robot_owned(current_user):
    data = flask.request.get_json() or {}
    data['username'] = current_user
    response, status = add_robot_owned(data)
    return flask.jsonify(response), status

@app.route('/robots_owned/<robot_id>', methods=['DELETE'])
@token_required
def handle_remove_robot_owned(current_user, robot_id):
    response, status = remove_robot_owned(current_user, robot_id)
    return flask.jsonify(response), status

@app.route('/subscriptions', methods=['POST'])
@token_required
def handle_create_subscription(current_user):
    data = flask.request.get_json() or {}
    data['username'] = current_user
    response, status = create_subscription(data)
    return flask.jsonify(response), status

@app.route('/subscriptions/<subscription_id>/cancel', methods=['POST'])
@token_required
def handle_cancel_subscription(current_user, subscription_id):
    response, status = cancel_subscription(current_user, subscription_id)
    return flask.jsonify(response), status

# -----------------------------------------------------------------------------
# Auto-bids (recurring demand templates)
# -----------------------------------------------------------------------------

@app.route('/auto_bids', methods=['GET'])
@token_required
def handle_list_auto_bids(current_user):
    response, status = list_auto_bids(current_user)
    return flask.jsonify(response), status

@app.route('/auto_bids', methods=['POST'])
@token_required
@limiter.limit(_STRICT_LIMIT)
def handle_create_auto_bid(current_user):
    """
    Deprecated create path — recurring subscription bids must be created via
    POST /bid with recurring=true. This handler forwards for backward compatibility.
    """
    data = flask.request.get_json() or {}
    data['username'] = current_user
    data['recurring'] = True
    data.setdefault('source', 'auto_bids_compat')
    response, status = create_bid_request(data)
    return flask.jsonify(response), status

@app.route('/auto_bids/<auto_bid_id>', methods=['POST'])
@token_required
def handle_update_auto_bid(current_user, auto_bid_id):
    data = flask.request.get_json() or {}
    response, status = update_auto_bid(current_user, auto_bid_id, data)
    return flask.jsonify(response), status

@app.route('/auto_bids/process', methods=['POST'])
@token_required
def handle_process_auto_bids(current_user):
    """Process due auto-bid templates for the authenticated user."""
    response, status = process_auto_bids_for_user(current_user)
    return flask.jsonify(response), status

# -----------------------------------------------------------------------------
# Contact discovery
# -----------------------------------------------------------------------------

@app.route('/account/discovery', methods=['GET'])
@token_required
def handle_get_discovery(current_user):
    response, status = get_contact_discovery(current_user)
    return flask.jsonify(response), status

@app.route('/account/discovery', methods=['POST'])
@token_required
@limiter.limit(_STRICT_LIMIT)
def handle_set_discovery(current_user):
    data = flask.request.get_json() or {}
    data['username'] = current_user
    response, status = set_contact_discovery(data)
    return flask.jsonify(response), status

@app.route('/account/discovery', methods=['DELETE'])
@token_required
@limiter.limit(_STRICT_LIMIT)
def handle_clear_discovery(current_user):
    response, status = set_contact_discovery({
        'username': current_user,
        'discoverable': False,
        'phones': [],
        'emails': [],
    })
    return flask.jsonify(response), status

@app.route('/contacts/match', methods=['POST'])
@token_required
@limiter.limit(_STRICT_LIMIT)
def handle_match_contacts(current_user):
    data = flask.request.get_json() or {}
    data['username'] = current_user
    response, status = match_contacts(data)
    return flask.jsonify(response), status

# -----------------------------------------------------------------------------
# App update manifest (CORS-friendly for Capacitor WebView)
# -----------------------------------------------------------------------------

@app.route('/app/version', methods=['GET'])
def app_version_manifest():
    """
    Public app update manifest for The RSE Android sideload APK.
    Served from the API so mobile WebViews can fetch with CORS (unlike some static hosts).
    """
    import os
    candidates = [
        os.path.join(os.path.dirname(__file__), 'apk', 'version.json'),
        os.path.join(os.getcwd(), 'apk', 'version.json'),
        '/var/www/theservicesexchange/apk/version.json',
    ]
    for path in candidates:
        try:
            if os.path.isfile(path):
                with open(path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                resp = flask.jsonify(data)
                resp.headers['Cache-Control'] = 'no-store'
                return resp, 200
        except Exception as e:
            logger.warning(f"app/version read failed for {path}: {e}")
    return flask.jsonify({"error": "version manifest not found"}), 404

# -----------------------------------------------------------------------------
# Cosmetics Shop Endpoints (payments stubbed; XMoney pending)
# -----------------------------------------------------------------------------

@app.route('/shop/catalog', methods=['GET'])
def shop_catalog():
    """Public endpoint listing cosmetics items and payment providers."""
    response, status = handle_get_cosmetics_catalog()
    return flask.jsonify(response), status

@app.route('/shop/purchase', methods=['POST'])
@token_required
@limiter.limit(_STRICT_LIMIT)
def shop_purchase(current_user):
    data = flask.request.get_json() or {}
    data['username'] = current_user
    response, status = handle_purchase_cosmetic(data)
    return flask.jsonify(response), status

@app.route('/shop/equip', methods=['POST'])
@token_required
def shop_equip(current_user):
    data = flask.request.get_json() or {}
    data['username'] = current_user
    response, status = equip_cosmetic(data)
    return flask.jsonify(response), status

@app.route('/admin/credits', methods=['POST'])
@limiter.limit(_STRICT_LIMIT)
def admin_credits():
    """Stopgap admin-only credits adjustment, gated on a shared secret header (no admin-role system exists yet)."""
    if not hmac.compare_digest(flask.request.headers.get('X-Admin-Key', ''), _ADMIN_KEY):
        return flask.jsonify({"error": "Unauthorized"}), 401
    data = flask.request.get_json() or {}
    response, status = admin_adjust_credits(data)
    return flask.jsonify(response), status

@app.route('/admin/disputes', methods=['GET'])
def admin_disputes():
    """Stopgap admin-only dispute queue, gated on the shared secret header."""
    if not hmac.compare_digest(flask.request.headers.get('X-Admin-Key', ''), _ADMIN_KEY):
        return flask.jsonify({"error": "Unauthorized"}), 401
    response, status = admin_list_disputes(flask.request.args.get('status'))
    return flask.jsonify(response), status

@app.route('/admin/disputes/<dispute_id>/resolve', methods=['POST'])
def admin_resolve_dispute_route(dispute_id):
    """Stopgap admin-only dispute resolution, gated on the shared secret header."""
    if not hmac.compare_digest(flask.request.headers.get('X-Admin-Key', ''), _ADMIN_KEY):
        return flask.jsonify({"error": "Unauthorized"}), 401
    data = flask.request.get_json() or {}
    response, status = admin_resolve_dispute(dispute_id, data, admin='admin-key')
    return flask.jsonify(response), status

# -----------------------------------------------------------------------------
# Error Handlers
# -----------------------------------------------------------------------------

@app.errorhandler(404)
def not_found(error):
    return flask.jsonify({"error": "Endpoint not found"}), 404

@app.errorhandler(405)
def method_not_allowed(error):
    return flask.jsonify({"error": "Method not allowed"}), 405

@app.errorhandler(500)
def internal_error(error):
    logger.error(f"Internal server error: {str(error)}")
    return flask.jsonify({"error": "Internal server error"}), 500

application = app

if __name__ == '__main__':
    app.run(host=config.API_HOST, port=config.API_PORT, debug=False)
