from datetime import datetime, timezone
from functools import wraps
from io import BytesIO
from urllib.parse import urlsplit
from flask import render_template, flash, redirect, url_for, request, g, \
    current_app, abort
from flask_login import current_user, login_required
from flask_babel import _, get_locale
import sqlalchemy as sa
import sqlalchemy.orm as so
from langdetect import detect, LangDetectException
from PIL import Image
from app import db
from app.avatars import AVATAR_SIZE
from app.main.forms import EditProfileForm, EmptyForm, PostForm, SearchForm, \
    MessageForm, EventForm, PostSearchForm, ReportForm, REPORT_REASON_LABELS
from app.models import User, Post, Message, Notification, Event, Rsvp, \
    Report, AlreadyReportedError, ReportResolvedError, PastEventError, \
    going_counts, bookmarked_post_ids, RSVP_GOING, RSVP_NOT_GOING
from app.post_search import SearchError, parse_search_args, search_query
from app.translate import translate
from app.main import bp

RSVP_REMOVE = 'remove'
AVATAR_MIN_SIZE = 16
AVATAR_CACHE_SECONDS = 24 * 60 * 60


@bp.before_app_request
def before_request():
    if current_user.is_authenticated:
        current_user.last_seen = datetime.now(timezone.utc)
        db.session.commit()
        g.search_form = SearchForm()
    g.locale = str(get_locale())


@bp.route('/', methods=['GET', 'POST'])
@bp.route('/index', methods=['GET', 'POST'])
@login_required
def index():
    form = PostForm()
    if form.validate_on_submit():
        try:
            language = detect(form.post.data)
        except LangDetectException:
            language = ''
        post = Post(body=form.post.data, author=current_user,
                    language=language)
        db.session.add(post)
        db.session.commit()
        flash(_('Your post is now live!'))
        return redirect(url_for('main.index'))
    page = request.args.get('page', 1, type=int)
    posts = db.paginate(current_user.following_posts(), page=page,
                        per_page=current_app.config['POSTS_PER_PAGE'],
                        error_out=False)
    next_url = url_for('main.index', page=posts.next_num) \
        if posts.has_next else None
    prev_url = url_for('main.index', page=posts.prev_num) \
        if posts.has_prev else None
    return render_template('index.html', title=_('Home'), form=form,
                           posts=posts.items, next_url=next_url,
                           prev_url=prev_url,
                           bookmarked_ids=bookmarked_ids_of(posts.items),
                           bookmark_form=EmptyForm(), report_links=True)


@bp.route('/explore')
@login_required
def explore():
    page = request.args.get('page', 1, type=int)
    query = sa.select(Post).where(Post.visible_to(current_user)).order_by(
        Post.timestamp.desc())
    posts = db.paginate(query, page=page,
                        per_page=current_app.config['POSTS_PER_PAGE'],
                        error_out=False)
    next_url = url_for('main.explore', page=posts.next_num) \
        if posts.has_next else None
    prev_url = url_for('main.explore', page=posts.prev_num) \
        if posts.has_prev else None
    return render_template('index.html', title=_('Explore'),
                           posts=posts.items, next_url=next_url,
                           prev_url=prev_url,
                           bookmarked_ids=bookmarked_ids_of(posts.items),
                           bookmark_form=EmptyForm(), report_links=True)


@bp.route('/user/<username>')
@login_required
def user(username):
    user = db.first_or_404(sa.select(User).where(User.username == username))
    page = request.args.get('page', 1, type=int)
    query = user.posts.select().where(
        Post.visible_to(current_user)).order_by(Post.timestamp.desc())
    posts = db.paginate(query, page=page,
                        per_page=current_app.config['POSTS_PER_PAGE'],
                        error_out=False)
    next_url = url_for('main.user', username=user.username,
                       page=posts.next_num) if posts.has_next else None
    prev_url = url_for('main.user', username=user.username,
                       page=posts.prev_num) if posts.has_prev else None
    form = EmptyForm()
    return render_template('user.html', user=user, posts=posts.items,
                           next_url=next_url, prev_url=prev_url, form=form,
                           bookmarked_ids=bookmarked_ids_of(posts.items),
                           bookmark_form=EmptyForm(), report_links=True)


@bp.route('/user/<username>/popup')
@login_required
def user_popup(username):
    user = db.first_or_404(sa.select(User).where(User.username == username))
    form = EmptyForm()
    return render_template('user_popup.html', user=user, form=form)


@bp.route('/edit_profile', methods=['GET', 'POST'])
@login_required
def edit_profile():
    # A field missing from the POST keeps its stored value, so a request
    # that only carries the picture leaves the username and bio alone.
    form = EditProfileForm(current_user.username, data={
        'username': current_user.username, 'about_me': current_user.about_me})
    if form.validate_on_submit():
        current_user.username = form.username.data
        current_user.about_me = form.about_me.data
        if form.avatar_png is not None:
            current_user.set_avatar(form.avatar_png)
        db.session.commit()
        flash(_('Your changes have been saved.'))
        return redirect(url_for('main.edit_profile'))
    return render_template('edit_profile.html', title=_('Edit Profile'),
                           form=form, remove_form=EmptyForm())


@bp.route('/edit_profile/remove_avatar', methods=['POST'])
@login_required
def remove_avatar():
    form = EmptyForm()
    if form.validate_on_submit():
        current_user.clear_avatar()
        db.session.commit()
        flash(_('Your picture has been removed.'))
    return redirect(url_for('main.edit_profile'))


@bp.route('/avatar/<int:id>')
def avatar_image(id):
    user = db.session.get(User, id)
    if user is None or not user.has_avatar:
        abort(404)
    size = request.args.get('s', AVATAR_SIZE, type=int)
    if not AVATAR_MIN_SIZE <= size <= AVATAR_SIZE:
        size = AVATAR_SIZE
    # avatar_data is deferred, so a revalidation costs no image read.
    etag = f'{user.id}-{user.avatar_updated_at:%Y%m%d%H%M%S%f}-{size}'
    if request.if_none_match.contains_weak(etag):
        response = current_app.response_class(
            status=304, mimetype='image/png')
    else:
        response = current_app.response_class(
            scaled_avatar(user.avatar_data, size), mimetype='image/png')
    response.set_etag(etag)
    response.cache_control.public = True
    response.cache_control.max_age = AVATAR_CACHE_SECONDS
    return response


def scaled_avatar(png, size):
    """The stored picture at size x size, never larger than it is."""
    image = Image.open(BytesIO(png))
    if size >= image.width:
        return png
    out = BytesIO()
    image.resize((size, size), Image.Resampling.LANCZOS).save(out, 'PNG')
    return out.getvalue()


@bp.route('/follow/<username>', methods=['POST'])
@login_required
def follow(username):
    form = EmptyForm()
    if form.validate_on_submit():
        user = db.session.scalar(
            sa.select(User).where(User.username == username))
        if user is None:
            flash(_('User %(username)s not found.', username=username))
            return redirect(url_for('main.index'))
        if user == current_user:
            flash(_('You cannot follow yourself!'))
            return redirect(url_for('main.user', username=username))
        current_user.follow(user)
        db.session.commit()
        flash(_('You are following %(username)s!', username=username))
        return redirect(url_for('main.user', username=username))
    else:
        return redirect(url_for('main.index'))


@bp.route('/unfollow/<username>', methods=['POST'])
@login_required
def unfollow(username):
    form = EmptyForm()
    if form.validate_on_submit():
        user = db.session.scalar(
            sa.select(User).where(User.username == username))
        if user is None:
            flash(_('User %(username)s not found.', username=username))
            return redirect(url_for('main.index'))
        if user == current_user:
            flash(_('You cannot unfollow yourself!'))
            return redirect(url_for('main.user', username=username))
        current_user.unfollow(user)
        db.session.commit()
        flash(_('You are not following %(username)s.', username=username))
        return redirect(url_for('main.user', username=username))
    else:
        return redirect(url_for('main.index'))


def bookmarked_ids_of(posts):
    return bookmarked_post_ids(current_user, [post.id for post in posts])


@bp.route('/saved')
@login_required
def saved():
    page = request.args.get('page', 1, type=int)
    posts = db.paginate(current_user.bookmarked_posts_select(), page=page,
                        per_page=current_app.config['POSTS_PER_PAGE'],
                        error_out=False)
    if posts.pages and page > posts.pages:
        return redirect(url_for('main.saved', page=posts.pages))
    next_url = url_for('main.saved', page=posts.next_num) \
        if posts.has_next else None
    prev_url = url_for('main.saved', page=posts.prev_num) \
        if posts.has_prev else None
    return render_template('saved.html', title=_('Saved'),
                           posts=posts.items, next_url=next_url,
                           prev_url=prev_url,
                           bookmarked_ids={post.id for post in posts.items},
                           bookmark_form=EmptyForm(), report_links=True)


@bp.route('/posts/<int:id>/bookmark', methods=['POST'])
@login_required
def bookmark_post(id):
    post = db.first_or_404(sa.select(Post).where(Post.id == id))
    if EmptyForm().validate_on_submit():
        current_user.bookmark(post)
    return redirect(post_redirect_url(post))


@bp.route('/posts/<int:id>/unbookmark', methods=['POST'])
@login_required
def unbookmark_post(id):
    post = db.first_or_404(sa.select(Post).where(Post.id == id))
    if EmptyForm().validate_on_submit():
        current_user.unbookmark(post)
    return redirect(post_redirect_url(post))


def post_redirect_url(post):
    target = local_next_target() or url_for('main.index')
    return '{}#post{}'.format(target.split('#', 1)[0], post.id)


def moderator_required(view):
    @wraps(view)
    @login_required
    def wrapped(*args, **kwargs):
        if not current_user.is_moderator:
            abort(403)
        return view(*args, **kwargs)
    return wrapped


@bp.route('/posts/<int:id>/report', methods=['GET', 'POST'])
@login_required
def report_post(id):
    post = db.first_or_404(
        sa.select(Post).where(Post.id == id, Post.visible_to(current_user)))
    if post.user_id == current_user.id:
        abort(403)
    form = ReportForm()
    if form.validate_on_submit():
        try:
            current_user.report_post(post, form.reason.data, form.note.data)
            flash(_('Thanks, a moderator will review this post.'))
        except AlreadyReportedError:
            flash(_('You have already reported this post.'))
        return redirect(post_redirect_url(post))
    return render_template('report.html', title=_('Report post'), form=form,
                           post=post,
                           next_target=local_next_target(request.values))


@bp.route('/reports')
@moderator_required
def reports():
    page = request.args.get('page', 1, type=int)
    query = Report.open_select().options(
        so.joinedload(Report.post).joinedload(Post.author),
        so.joinedload(Report.reporter))
    open_reports = db.paginate(
        query, page=page, per_page=current_app.config['POSTS_PER_PAGE'],
        error_out=False)
    next_url = url_for('main.reports', page=open_reports.next_num) \
        if open_reports.has_next else None
    prev_url = url_for('main.reports', page=open_reports.prev_num) \
        if open_reports.has_prev else None
    return render_template('reports.html', title=_('Reports'),
                           reports=open_reports.items, next_url=next_url,
                           prev_url=prev_url, resolve_form=EmptyForm(),
                           reason_labels=REPORT_REASON_LABELS)


@bp.route('/reports/<int:id>/hide', methods=['POST'])
@moderator_required
def hide_report(id):
    return resolve_report(id, Report.hide, _('The post has been hidden.'))


@bp.route('/reports/<int:id>/dismiss', methods=['POST'])
@moderator_required
def dismiss_report(id):
    return resolve_report(id, Report.dismiss,
                          _('The report has been dismissed.'))


def resolve_report(id, resolve, message):
    report = db.first_or_404(sa.select(Report).where(Report.id == id))
    if EmptyForm().validate_on_submit():
        try:
            resolve(report)
            flash(message)
        except ReportResolvedError:
            flash(_('This report has already been resolved.'))
    return redirect(url_for('main.reports'))


@bp.route('/translate', methods=['POST'])
@login_required
def translate_text():
    data = request.get_json()
    return {'text': translate(data['text'],
                              data['source_language'],
                              data['dest_language'])}


@bp.route('/search')
@login_required
def search():
    form = PostSearchForm()
    if not request.args:
        return render_template('search.html', title=_('Search'), form=form)
    try:
        criteria = parse_search_args(request.args)
    except SearchError as error:
        form[error.field].errors = [error.message]
        return render_template('search.html', title=_('Search'), form=form)
    posts = db.paginate(search_query(criteria, current_user),
                        page=criteria.page,
                        per_page=current_app.config['POSTS_PER_PAGE'],
                        error_out=False)
    next_url = search_url(criteria, posts.next_num) \
        if posts.has_next else None
    last_page = max(posts.pages, 1)
    prev_url = search_url(criteria, min(criteria.page - 1, last_page)) \
        if posts.has_prev else None
    return render_template('search.html', title=_('Search'), form=form,
                           searched=True, total=posts.total,
                           posts=posts.items, next_url=next_url,
                           prev_url=prev_url,
                           bookmarked_ids=bookmarked_ids_of(posts.items),
                           bookmark_form=EmptyForm(), report_links=True)


def search_url(criteria, page):
    params = {'q': criteria.q, 'page': page}
    if criteria.author:
        params['author'] = criteria.author
    if criteria.date_from:
        params['from'] = criteria.date_from.isoformat()
    if criteria.date_to:
        params['to'] = criteria.date_to.isoformat()
    if criteria.followed:
        params['followed'] = '1'
    return url_for('main.search', **params)


@bp.route('/send_message/<recipient>', methods=['GET', 'POST'])
@login_required
def send_message(recipient):
    user = db.first_or_404(sa.select(User).where(User.username == recipient))
    form = MessageForm()
    if form.validate_on_submit():
        msg = Message(author=current_user, recipient=user,
                      body=form.message.data)
        db.session.add(msg)
        user.add_notification('unread_message_count',
                              user.unread_message_count())
        db.session.commit()
        flash(_('Your message has been sent.'))
        return redirect(url_for('main.user', username=recipient))
    return render_template('send_message.html', title=_('Send Message'),
                           form=form, recipient=recipient)


@bp.route('/messages')
@login_required
def messages():
    current_user.last_message_read_time = datetime.now(timezone.utc)
    current_user.add_notification('unread_message_count', 0)
    db.session.commit()
    page = request.args.get('page', 1, type=int)
    query = current_user.messages_received.select().order_by(
        Message.timestamp.desc())
    messages = db.paginate(query, page=page,
                           per_page=current_app.config['POSTS_PER_PAGE'],
                           error_out=False)
    next_url = url_for('main.messages', page=messages.next_num) \
        if messages.has_next else None
    prev_url = url_for('main.messages', page=messages.prev_num) \
        if messages.has_prev else None
    return render_template('messages.html', messages=messages.items,
                           next_url=next_url, prev_url=prev_url)


@bp.route('/export_posts')
@login_required
def export_posts():
    if current_user.get_task_in_progress('export_posts'):
        flash(_('An export task is currently in progress'))
    else:
        current_user.launch_task('export_posts', _('Exporting posts...'))
        db.session.commit()
    return redirect(url_for('main.user', username=current_user.username))


@bp.route('/notifications')
@login_required
def notifications():
    since = request.args.get('since', 0.0, type=float)
    query = current_user.notifications.select().where(
        Notification.timestamp > since).order_by(Notification.timestamp.asc())
    notifications = db.session.scalars(query)
    return [{
        'name': n.name,
        'data': n.get_data(),
        'timestamp': n.timestamp
    } for n in notifications]


@bp.route('/events', methods=['GET', 'POST'])
@login_required
def events():
    form = EventForm()
    if form.validate_on_submit():
        description = (form.description.data or '').strip()
        event = Event(title=form.title.data, starts_at=form.starts_at.data,
                      location=form.location.data,
                      description=description or None, author=current_user)
        db.session.add(event)
        db.session.commit()
        flash(_('Your event has been created.'))
        return redirect(url_for('main.events'))
    page = request.args.get('page', 1, type=int)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    query = sa.select(Event).where(Event.starts_at > now).order_by(
        Event.starts_at.asc(), Event.id.asc())
    upcoming = db.paginate(query, page=page,
                           per_page=current_app.config['POSTS_PER_PAGE'],
                           error_out=False)
    next_url = url_for('main.events', page=upcoming.next_num) \
        if upcoming.has_next else None
    prev_url = url_for('main.events', page=upcoming.prev_num) \
        if upcoming.has_prev else None
    event_ids = [event.id for event in upcoming.items]
    return render_template('events.html', title=_('Events'), form=form,
                           delete_form=EmptyForm(), events=upcoming.items,
                           going_counts=going_counts(event_ids),
                           rsvp_statuses=rsvp_statuses_of(current_user,
                                                          event_ids),
                           rsvp_form=EmptyForm(),
                           next_url=next_url, prev_url=prev_url)


def rsvp_statuses_of(user, event_ids):
    if not event_ids:
        return {}
    query = sa.select(Rsvp.event_id, Rsvp.status).where(
        Rsvp.user_id == user.id, Rsvp.event_id.in_(event_ids))
    return dict(db.session.execute(query).tuples().all())


def local_next_target(values=None):
    target = (request.form if values is None else values).get('next', '')
    parts = urlsplit(target)
    if target.startswith('/') and not target.startswith('//') \
            and '\\' not in target and not parts.scheme \
            and not parts.netloc:
        return target
    return None


def rsvp_redirect_url(event):
    return local_next_target() or url_for('main.event_detail', id=event.id)


@bp.route('/events/<int:id>/delete', methods=['POST'])
@login_required
def delete_event(id):
    event = db.first_or_404(sa.select(Event).where(Event.id == id))
    if event.user_id != current_user.id:
        abort(403)
    form = EmptyForm()
    if form.validate_on_submit():
        db.session.delete(event)
        db.session.commit()
        flash(_('Your event has been deleted.'))
    return redirect(url_for('main.events'))


@bp.route('/events/<int:id>')
@login_required
def event_detail(id):
    event = db.first_or_404(sa.select(Event).where(Event.id == id))
    page = request.args.get('page', 1, type=int)
    attendees = db.paginate(event.attendees_select(), page=page,
                            per_page=current_app.config['POSTS_PER_PAGE'],
                            error_out=False)
    next_url = url_for('main.event_detail', id=event.id,
                       page=attendees.next_num) \
        if attendees.has_next else None
    prev_url = url_for('main.event_detail', id=event.id,
                       page=attendees.prev_num) \
        if attendees.has_prev else None
    rsvp = event.rsvp_of(current_user)
    return render_template('event.html', title=event.title, event=event,
                           going_count=event.going_count(),
                           my_status=rsvp.status if rsvp else None,
                           attendees=attendees.items, rsvp_form=EmptyForm(),
                           next_url=next_url, prev_url=prev_url)


@bp.route('/events/<int:id>/rsvp', methods=['POST'])
@login_required
def rsvp_event(id):
    event = db.first_or_404(sa.select(Event).where(Event.id == id))
    status = request.form.get('status')
    form = EmptyForm()
    if form.validate_on_submit() and \
            status in (RSVP_GOING, RSVP_NOT_GOING, RSVP_REMOVE):
        try:
            if status == RSVP_REMOVE:
                event.clear_rsvp(current_user)
                flash(_('Your RSVP has been removed.'))
            else:
                event.set_rsvp(current_user, status)
                if status == RSVP_GOING:
                    flash(_('You are going to this event.'))
                else:
                    flash(_('You are not going to this event.'))
        except PastEventError:
            flash(_('You cannot RSVP to a past event.'))
    return redirect(rsvp_redirect_url(event))


@bp.route('/my_rsvps')
@login_required
def my_rsvps():
    page = request.args.get('page', 1, type=int)
    upcoming = db.paginate(current_user.upcoming_going_select(), page=page,
                           per_page=current_app.config['POSTS_PER_PAGE'],
                           error_out=False)
    next_url = url_for('main.my_rsvps', page=upcoming.next_num) \
        if upcoming.has_next else None
    prev_url = url_for('main.my_rsvps', page=upcoming.prev_num) \
        if upcoming.has_prev else None
    return render_template('my_rsvps.html', title=_('My RSVPs'),
                           events=upcoming.items, next_url=next_url,
                           prev_url=prev_url)
