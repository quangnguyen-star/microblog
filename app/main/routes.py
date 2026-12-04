from datetime import datetime, timezone
from urllib.parse import urlsplit
from flask import render_template, flash, redirect, url_for, request, g, \
    current_app, abort
from flask_login import current_user, login_required
from flask_babel import _, get_locale
import sqlalchemy as sa
from langdetect import detect, LangDetectException
from app import db
from app.main.forms import EditProfileForm, EmptyForm, PostForm, SearchForm, \
    MessageForm, EventForm
from app.models import User, Post, Message, Notification, Event, Rsvp, \
    PastEventError, going_counts, RSVP_GOING, RSVP_NOT_GOING
from app.translate import translate
from app.main import bp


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
                           prev_url=prev_url)


@bp.route('/explore')
@login_required
def explore():
    page = request.args.get('page', 1, type=int)
    query = sa.select(Post).order_by(Post.timestamp.desc())
    posts = db.paginate(query, page=page,
                        per_page=current_app.config['POSTS_PER_PAGE'],
                        error_out=False)
    next_url = url_for('main.explore', page=posts.next_num) \
        if posts.has_next else None
    prev_url = url_for('main.explore', page=posts.prev_num) \
        if posts.has_prev else None
    return render_template('index.html', title=_('Explore'),
                           posts=posts.items, next_url=next_url,
                           prev_url=prev_url)


@bp.route('/user/<username>')
@login_required
def user(username):
    user = db.first_or_404(sa.select(User).where(User.username == username))
    page = request.args.get('page', 1, type=int)
    query = user.posts.select().order_by(Post.timestamp.desc())
    posts = db.paginate(query, page=page,
                        per_page=current_app.config['POSTS_PER_PAGE'],
                        error_out=False)
    next_url = url_for('main.user', username=user.username,
                       page=posts.next_num) if posts.has_next else None
    prev_url = url_for('main.user', username=user.username,
                       page=posts.prev_num) if posts.has_prev else None
    form = EmptyForm()
    return render_template('user.html', user=user, posts=posts.items,
                           next_url=next_url, prev_url=prev_url, form=form)


@bp.route('/user/<username>/popup')
@login_required
def user_popup(username):
    user = db.first_or_404(sa.select(User).where(User.username == username))
    form = EmptyForm()
    return render_template('user_popup.html', user=user, form=form)


@bp.route('/edit_profile', methods=['GET', 'POST'])
@login_required
def edit_profile():
    form = EditProfileForm(current_user.username)
    if form.validate_on_submit():
        current_user.username = form.username.data
        current_user.about_me = form.about_me.data
        db.session.commit()
        flash(_('Your changes have been saved.'))
        return redirect(url_for('main.edit_profile'))
    elif request.method == 'GET':
        form.username.data = current_user.username
        form.about_me.data = current_user.about_me
    return render_template('edit_profile.html', title=_('Edit Profile'),
                           form=form)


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
    if not g.search_form.validate():
        return redirect(url_for('main.explore'))
    page = request.args.get('page', 1, type=int)
    posts, total = Post.search(g.search_form.q.data, page,
                               current_app.config['POSTS_PER_PAGE'])
    next_url = url_for('main.search', q=g.search_form.q.data, page=page + 1) \
        if total > page * current_app.config['POSTS_PER_PAGE'] else None
    prev_url = url_for('main.search', q=g.search_form.q.data, page=page - 1) \
        if page > 1 else None
    return render_template('search.html', title=_('Search'), posts=posts,
                           next_url=next_url, prev_url=prev_url)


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


RSVP_REMOVE = 'remove'


def rsvp_statuses(user, event_ids):
    """The user's RSVP status for each of the given events that has one."""
    if not event_ids:
        return {}
    query = sa.select(Rsvp.event_id, Rsvp.status).where(
        Rsvp.user_id == user.id, Rsvp.event_id.in_(event_ids))
    return dict(db.session.execute(query).tuples().all())


def local_path(target, default):
    """target if it is a path on this site, otherwise default."""
    if not target or not target.startswith('/') or '\\' in target \
            or any(ord(char) < 32 for char in target):
        return default
    parts = urlsplit(target)
    if parts.scheme or parts.netloc:
        return default
    return target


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
                           going_by_event=going_counts(event_ids),
                           my_rsvp_status=rsvp_statuses(current_user,
                                                        event_ids),
                           rsvp_form=EmptyForm(),
                           rsvp_next=url_for('main.events',
                                             page=page if page > 1 else None),
                           next_url=next_url, prev_url=prev_url)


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
                       page=attendees.next_num) if attendees.has_next else None
    prev_url = url_for('main.event_detail', id=event.id,
                       page=attendees.prev_num) if attendees.has_prev else None
    return render_template('event.html', title=event.title, event=event,
                           going_count=attendees.total,
                           attendees=attendees.items,
                           my_rsvp_status=rsvp_statuses(current_user,
                                                        [event.id]),
                           rsvp_form=EmptyForm(),
                           rsvp_next=url_for('main.event_detail',
                                             id=event.id),
                           next_url=next_url, prev_url=prev_url)


@bp.route('/events/<int:id>/rsvp', methods=['POST'])
@login_required
def rsvp_event(id):
    event = db.first_or_404(sa.select(Event).where(Event.id == id))
    destination = local_path(request.form.get('next'),
                             url_for('main.event_detail', id=event.id))
    form = EmptyForm()
    status = request.form.get('status')
    if not form.validate_on_submit() or \
            status not in (RSVP_GOING, RSVP_NOT_GOING, RSVP_REMOVE):
        return redirect(destination)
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
    return redirect(destination)


@bp.route('/my_rsvps')
@login_required
def my_rsvps():
    page = request.args.get('page', 1, type=int)
    going = db.paginate(current_user.upcoming_going_select(), page=page,
                        per_page=current_app.config['POSTS_PER_PAGE'],
                        error_out=False)
    next_url = url_for('main.my_rsvps', page=going.next_num) \
        if going.has_next else None
    prev_url = url_for('main.my_rsvps', page=going.prev_num) \
        if going.has_prev else None
    return render_template('my_rsvps.html', title=_('My RSVPs'),
                           events=going.items, next_url=next_url,
                           prev_url=prev_url)
