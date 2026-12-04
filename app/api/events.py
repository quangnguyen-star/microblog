import sqlalchemy as sa
import sqlalchemy.orm as so
from flask import request
from app import db
from app.models import (Event, User, PastEventError, RSVP_STATUSES,
                        naive_utcnow)
from app.api import bp
from app.api.auth import token_auth
from app.api.errors import bad_request


@bp.route('/events', methods=['GET'])
@token_auth.login_required
def get_events():
    page = request.args.get('page', 1, type=int)
    per_page = min(request.args.get('per_page', 10, type=int), 100)
    query = (
        sa.select(Event)
        .where(Event.starts_at > naive_utcnow())
        .order_by(Event.starts_at, Event.id)
        .options(so.joinedload(Event.author))
    )
    return Event.to_collection_dict(query, page, per_page, 'api.get_events')


@bp.route('/events/<int:id>/attendees', methods=['GET'])
@token_auth.login_required
def get_event_attendees(id):
    event = db.get_or_404(Event, id)
    page = request.args.get('page', 1, type=int)
    per_page = min(request.args.get('per_page', 10, type=int), 100)
    return User.to_collection_dict(event.attendees_select(), page, per_page,
                                   'api.get_event_attendees', id=id)


@bp.route('/events/<int:id>/rsvp', methods=['POST'])
@token_auth.login_required
def rsvp_event(id):
    event = db.get_or_404(Event, id)
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return bad_request('must include a JSON object with a status field')
    status = data.get('status')
    if status not in RSVP_STATUSES:
        return bad_request('status must be one of: ' +
                           ', '.join(RSVP_STATUSES))
    user = token_auth.current_user()
    user_id = user.id
    try:
        event.set_rsvp(user, status)
    except PastEventError:
        return bad_request('cannot RSVP to a past event')
    return {
        'event_id': id,
        'user_id': user_id,
        'status': status,
        'going_count': event.going_count()
    }
