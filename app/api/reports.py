import sqlalchemy as sa
import sqlalchemy.orm as so
from flask import request, abort
from app import db
from app.models import (AlreadyReportedError, OwnPostReportError, Post,
                        REPORT_REASONS, Report, ReportResolvedError)
from app.api import bp
from app.api.auth import token_auth
from app.api.errors import bad_request

MAX_NOTE_LENGTH = 300


def require_moderator():
    if not token_auth.current_user().is_moderator:
        abort(403)


def resolve_report(id, resolve):
    require_moderator()
    report = db.get_or_404(Report, id)
    try:
        resolve(report)
    except ReportResolvedError:
        return bad_request('report has already been resolved')
    return report.to_dict()


@bp.route('/posts/<int:id>/report', methods=['POST'])
@token_auth.login_required
def report_post(id):
    user = token_auth.current_user()
    post = db.session.scalar(
        sa.select(Post).where(Post.id == id, Post.visible_to(user)))
    if post is None:
        abort(404)
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return bad_request('must include a JSON object with a reason field')
    reason = data.get('reason')
    if not isinstance(reason, str) or reason.lower() not in REPORT_REASONS:
        return bad_request('reason must be one of: ' +
                           ', '.join(REPORT_REASONS))
    note = data.get('note')
    if note is not None:
        if not isinstance(note, str):
            return bad_request('note must be a string')
        note = note.strip()
        if len(note) > MAX_NOTE_LENGTH:
            return bad_request(
                f'note must be at most {MAX_NOTE_LENGTH} characters')
    try:
        report = user.report_post(post, reason.lower(), note)
    except OwnPostReportError:
        return bad_request('you cannot report your own post')
    except AlreadyReportedError:
        return bad_request('you have already reported this post')
    return report.to_dict(), 201


@bp.route('/reports', methods=['GET'])
@token_auth.login_required
def get_reports():
    require_moderator()
    page = request.args.get('page', 1, type=int)
    per_page = min(request.args.get('per_page', 10, type=int), 100)
    query = Report.open_select().options(
        so.joinedload(Report.post).joinedload(Post.author),
        so.joinedload(Report.reporter))
    return Report.to_collection_dict(query, page, per_page, 'api.get_reports')


@bp.route('/reports/<int:id>/hide', methods=['POST'])
@token_auth.login_required
def hide_report(id):
    return resolve_report(id, Report.hide)


@bp.route('/reports/<int:id>/dismiss', methods=['POST'])
@token_auth.login_required
def dismiss_report(id):
    return resolve_report(id, Report.dismiss)
