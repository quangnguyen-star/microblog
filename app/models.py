from datetime import datetime, timezone, timedelta
from hashlib import md5
import json
import secrets
from time import time
from typing import Optional
import sqlalchemy as sa
import sqlalchemy.orm as so
from flask import current_app, url_for
from flask_login import UserMixin
from werkzeug.security import generate_password_hash, check_password_hash
import jwt
import redis
import rq
from app import db, login


class PaginatedAPIMixin(object):
    @staticmethod
    def to_collection_dict(query, page, per_page, endpoint, **kwargs):
        resources = db.paginate(query, page=page, per_page=per_page,
                                error_out=False)
        data = {
            'items': [item.to_dict() for item in resources.items],
            '_meta': {
                'page': page,
                'per_page': per_page,
                'total_pages': resources.pages,
                'total_items': resources.total
            },
            '_links': {
                'self': url_for(endpoint, page=page, per_page=per_page,
                                **kwargs),
                'next': url_for(endpoint, page=page + 1, per_page=per_page,
                                **kwargs) if resources.has_next else None,
                'prev': url_for(endpoint, page=page - 1, per_page=per_page,
                                **kwargs) if resources.has_prev else None
            }
        }
        return data


RSVP_GOING = 'going'
RSVP_NOT_GOING = 'not_going'
RSVP_STATUSES = (RSVP_GOING, RSVP_NOT_GOING)


class PastEventError(Exception):
    """An RSVP was changed or withdrawn after its event had started."""


REPORT_REASONS = ('spam', 'harassment', 'other')
REPORT_OPEN = 'open'
REPORT_HIDDEN = 'hidden'
REPORT_DISMISSED = 'dismissed'


class OwnPostReportError(Exception):
    """A user tried to report their own post."""


class AlreadyReportedError(Exception):
    """A user tried to report a post they had already reported."""


class ReportResolvedError(Exception):
    """A report was hidden or dismissed after a moderator had resolved it."""


def naive_utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


followers = sa.Table(
    'followers',
    db.metadata,
    sa.Column('follower_id', sa.Integer, sa.ForeignKey('user.id'),
              primary_key=True),
    sa.Column('followed_id', sa.Integer, sa.ForeignKey('user.id'),
              primary_key=True)
)


class User(PaginatedAPIMixin, UserMixin, db.Model):
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    username: so.Mapped[str] = so.mapped_column(sa.String(64), index=True,
                                                unique=True)
    email: so.Mapped[str] = so.mapped_column(sa.String(120), index=True,
                                             unique=True)
    password_hash: so.Mapped[Optional[str]] = so.mapped_column(sa.String(256))
    about_me: so.Mapped[Optional[str]] = so.mapped_column(sa.String(140))
    last_seen: so.Mapped[Optional[datetime]] = so.mapped_column(
        default=lambda: datetime.now(timezone.utc))
    last_message_read_time: so.Mapped[Optional[datetime]]
    token: so.Mapped[Optional[str]] = so.mapped_column(
        sa.String(32), index=True, unique=True)
    token_expiration: so.Mapped[Optional[datetime]]
    avatar_data: so.Mapped[Optional[bytes]] = so.mapped_column(
        sa.LargeBinary, deferred=True)
    avatar_updated_at: so.Mapped[Optional[datetime]]
    is_moderator: so.Mapped[bool] = so.mapped_column(
        default=False, server_default=sa.false())

    posts: so.WriteOnlyMapped['Post'] = so.relationship(
        back_populates='author')
    following: so.WriteOnlyMapped['User'] = so.relationship(
        secondary=followers, primaryjoin=(followers.c.follower_id == id),
        secondaryjoin=(followers.c.followed_id == id),
        back_populates='followers')
    followers: so.WriteOnlyMapped['User'] = so.relationship(
        secondary=followers, primaryjoin=(followers.c.followed_id == id),
        secondaryjoin=(followers.c.follower_id == id),
        back_populates='following')
    messages_sent: so.WriteOnlyMapped['Message'] = so.relationship(
        foreign_keys='Message.sender_id', back_populates='author')
    messages_received: so.WriteOnlyMapped['Message'] = so.relationship(
        foreign_keys='Message.recipient_id', back_populates='recipient')
    notifications: so.WriteOnlyMapped['Notification'] = so.relationship(
        back_populates='user')
    tasks: so.WriteOnlyMapped['Task'] = so.relationship(back_populates='user')
    events: so.WriteOnlyMapped['Event'] = so.relationship(
        back_populates='author')

    def __repr__(self):
        return '<User {}>'.format(self.username)

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

    @property
    def has_avatar(self):
        return self.avatar_updated_at is not None

    def set_avatar(self, png):
        self.avatar_data = png
        self.avatar_updated_at = naive_utcnow()

    def clear_avatar(self):
        self.avatar_data = None
        self.avatar_updated_at = None

    def avatar(self, size, _external=False):
        if self.has_avatar:
            version = int(self.avatar_updated_at.replace(
                tzinfo=timezone.utc).timestamp())
            return url_for('main.avatar_image', id=self.id, s=size,
                           v=version, _external=_external)
        digest = md5(self.email.lower().encode('utf-8')).hexdigest()
        return f'https://www.gravatar.com/avatar/{digest}?d=identicon&s={size}'

    def follow(self, user):
        if not self.is_following(user):
            self.following.add(user)

    def unfollow(self, user):
        if self.is_following(user):
            self.following.remove(user)

    def is_following(self, user):
        query = self.following.select().where(User.id == user.id)
        return db.session.scalar(query) is not None

    def followers_count(self):
        query = sa.select(sa.func.count()).select_from(
            self.followers.select().subquery())
        return db.session.scalar(query)

    def following_count(self):
        query = sa.select(sa.func.count()).select_from(
            self.following.select().subquery())
        return db.session.scalar(query)

    def following_posts(self):
        Author = so.aliased(User)
        Follower = so.aliased(User)
        return (
            sa.select(Post)
            .join(Post.author.of_type(Author))
            .join(Author.followers.of_type(Follower), isouter=True)
            .where(sa.or_(
                Follower.id == self.id,
                Author.id == self.id,
            ))
            .where(Post.visible_to(self))
            .group_by(Post)
            .order_by(Post.timestamp.desc())
        )

    def get_reset_password_token(self, expires_in=600):
        return jwt.encode(
            {'reset_password': self.id, 'exp': time() + expires_in},
            current_app.config['SECRET_KEY'], algorithm='HS256')

    @staticmethod
    def verify_reset_password_token(token):
        try:
            id = jwt.decode(token, current_app.config['SECRET_KEY'],
                            algorithms=['HS256'])['reset_password']
        except Exception:
            return
        return db.session.get(User, id)

    def unread_message_count(self):
        last_read_time = self.last_message_read_time or datetime(1900, 1, 1)
        query = sa.select(Message).where(Message.recipient == self,
                                         Message.timestamp > last_read_time)
        return db.session.scalar(sa.select(sa.func.count()).select_from(
            query.subquery()))

    def add_notification(self, name, data):
        db.session.execute(self.notifications.delete().where(
            Notification.name == name))
        n = Notification(name=name, payload_json=json.dumps(data), user=self)
        db.session.add(n)
        return n

    def launch_task(self, name, description, *args, **kwargs):
        rq_job = current_app.task_queue.enqueue(f'app.tasks.{name}', self.id,
                                                *args, **kwargs)
        task = Task(id=rq_job.get_id(), name=name, description=description,
                    user=self)
        db.session.add(task)
        return task

    def get_tasks_in_progress(self):
        query = self.tasks.select().where(Task.complete == False)
        return db.session.scalars(query)

    def get_task_in_progress(self, name):
        query = self.tasks.select().where(Task.name == name,
                                          Task.complete == False)
        return db.session.scalar(query)

    def posts_count(self):
        query = sa.select(sa.func.count()).select_from(
            self.posts.select().subquery())
        return db.session.scalar(query)

    def upcoming_going_select(self):
        return (
            sa.select(Event)
            .join(Rsvp, Rsvp.event_id == Event.id)
            .where(Rsvp.user_id == self.id, Rsvp.status == RSVP_GOING,
                   Event.starts_at > naive_utcnow())
            .order_by(Event.starts_at, Event.id)
        )

    def bookmark(self, post):
        """Save the post for this user and commit; False if already saved.

        Two first-time saves of the same post can race past has_bookmarked();
        the loser hits the unique constraint, so it rolls back and reports
        the post as already saved. The winner's row, and its timestamp, stay.
        """
        if self.has_bookmarked(post):
            return False
        db.session.add(Bookmark(user=self, post=post))
        try:
            db.session.commit()
        except sa.exc.IntegrityError:
            db.session.rollback()
            existing = db.session.scalar(sa.select(Bookmark.id).where(
                Bookmark.user_id == self.id, Bookmark.post_id == post.id))
            if existing is None:
                raise
            return False
        return True

    def unbookmark(self, post):
        """Remove the user's bookmark and commit; False if they had none."""
        result = db.session.execute(sa.delete(Bookmark).where(
            Bookmark.user_id == self.id, Bookmark.post_id == post.id))
        db.session.commit()
        return result.rowcount > 0

    def has_bookmarked(self, post):
        query = sa.select(Bookmark.id).where(Bookmark.user_id == self.id,
                                             Bookmark.post_id == post.id)
        return db.session.scalar(query) is not None

    def bookmarked_posts_select(self):
        return (
            sa.select(Post)
            .join(Bookmark, Bookmark.post_id == Post.id)
            .where(Bookmark.user_id == self.id, Post.visible_to(self))
            .order_by(Bookmark.timestamp.desc(), Bookmark.id.desc())
        )

    def report_post(self, post, reason, note):
        """Report the post to the moderators and commit; returns the Report.

        A user has one report per post for good, even after a moderator has
        resolved it. Two first-time reports can race past has_reported(); the
        loser hits the unique constraint, so it rolls back and is told the
        post was already reported.
        """
        if reason not in REPORT_REASONS:
            raise ValueError(f'invalid report reason: {reason!r}')
        if post.user_id == self.id:
            raise OwnPostReportError(
                f'user {self.id} wrote post {post.id}')
        if self.has_reported(post):
            raise AlreadyReportedError(
                f'user {self.id} already reported post {post.id}')
        report = Report(reporter=self, post=post, reason=reason,
                        note=(note or '').strip() or None)
        db.session.add(report)
        try:
            db.session.commit()
        except sa.exc.IntegrityError:
            db.session.rollback()
            existing = db.session.scalar(sa.select(Report.id).where(
                Report.reporter_id == self.id, Report.post_id == post.id))
            if existing is None:
                raise
            raise AlreadyReportedError(
                f'user {self.id} already reported post {post.id}')
        return report

    def has_reported(self, post):
        query = sa.select(Report.id).where(Report.reporter_id == self.id,
                                           Report.post_id == post.id)
        return db.session.scalar(query) is not None

    def to_dict(self, include_email=False):
        data = {
            'id': self.id,
            'username': self.username,
            'last_seen': self.last_seen.replace(
                tzinfo=timezone.utc).isoformat(),
            'about_me': self.about_me,
            'post_count': self.posts_count(),
            'follower_count': self.followers_count(),
            'following_count': self.following_count(),
            '_links': {
                'self': url_for('api.get_user', id=self.id),
                'followers': url_for('api.get_followers', id=self.id),
                'following': url_for('api.get_following', id=self.id),
                'avatar': self.avatar(128, _external=True)
            }
        }
        if include_email:
            data['email'] = self.email
        return data

    def from_dict(self, data, new_user=False):
        for field in ['username', 'email', 'about_me']:
            if field in data:
                setattr(self, field, data[field])
        if new_user and 'password' in data:
            self.set_password(data['password'])

    def get_token(self, expires_in=3600):
        now = datetime.now(timezone.utc)
        if self.token and self.token_expiration.replace(
                tzinfo=timezone.utc) > now + timedelta(seconds=60):
            return self.token
        self.token = secrets.token_hex(16)
        self.token_expiration = now + timedelta(seconds=expires_in)
        db.session.add(self)
        return self.token

    def revoke_token(self):
        self.token_expiration = datetime.now(timezone.utc) - timedelta(
            seconds=1)

    @staticmethod
    def check_token(token):
        user = db.session.scalar(sa.select(User).where(User.token == token))
        if user is None or user.token_expiration.replace(
                tzinfo=timezone.utc) < datetime.now(timezone.utc):
            return None
        return user


@login.user_loader
def load_user(id):
    return db.session.get(User, int(id))


class Post(PaginatedAPIMixin, db.Model):
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    body: so.Mapped[str] = so.mapped_column(sa.String(140))
    timestamp: so.Mapped[datetime] = so.mapped_column(
        index=True, default=lambda: datetime.now(timezone.utc))
    user_id: so.Mapped[int] = so.mapped_column(sa.ForeignKey(User.id),
                                               index=True)
    language: so.Mapped[Optional[str]] = so.mapped_column(sa.String(5))
    hidden: so.Mapped[bool] = so.mapped_column(
        default=False, server_default=sa.false())

    author: so.Mapped[User] = so.relationship(back_populates='posts')

    def __repr__(self):
        return '<Post {}>'.format(self.body)

    @classmethod
    def visible_to(cls, user):
        """Clause for posts the user may see: not hidden, or their own."""
        return sa.or_(cls.hidden == sa.false(), cls.user_id == user.id)

    def to_dict(self):
        return {
            'id': self.id,
            'body': self.body,
            'timestamp': self.timestamp.replace(
                tzinfo=timezone.utc).isoformat(),
            'language': self.language,
            'author': {
                'id': self.author.id,
                'username': self.author.username,
            },
        }


class Message(db.Model):
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    sender_id: so.Mapped[int] = so.mapped_column(sa.ForeignKey(User.id),
                                                 index=True)
    recipient_id: so.Mapped[int] = so.mapped_column(sa.ForeignKey(User.id),
                                                    index=True)
    body: so.Mapped[str] = so.mapped_column(sa.String(140))
    timestamp: so.Mapped[datetime] = so.mapped_column(
        index=True, default=lambda: datetime.now(timezone.utc))

    author: so.Mapped[User] = so.relationship(
        foreign_keys='Message.sender_id',
        back_populates='messages_sent')
    recipient: so.Mapped[User] = so.relationship(
        foreign_keys='Message.recipient_id',
        back_populates='messages_received')

    def __repr__(self):
        return '<Message {}>'.format(self.body)


class Notification(db.Model):
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    name: so.Mapped[str] = so.mapped_column(sa.String(128), index=True)
    user_id: so.Mapped[int] = so.mapped_column(sa.ForeignKey(User.id),
                                               index=True)
    timestamp: so.Mapped[float] = so.mapped_column(index=True, default=time)
    payload_json: so.Mapped[str] = so.mapped_column(sa.Text)

    user: so.Mapped[User] = so.relationship(back_populates='notifications')

    def get_data(self):
        return json.loads(str(self.payload_json))


class Task(db.Model):
    id: so.Mapped[str] = so.mapped_column(sa.String(36), primary_key=True)
    name: so.Mapped[str] = so.mapped_column(sa.String(128), index=True)
    description: so.Mapped[Optional[str]] = so.mapped_column(sa.String(128))
    user_id: so.Mapped[int] = so.mapped_column(sa.ForeignKey(User.id))
    complete: so.Mapped[bool] = so.mapped_column(default=False)

    user: so.Mapped[User] = so.relationship(back_populates='tasks')

    def get_rq_job(self):
        try:
            rq_job = rq.job.Job.fetch(self.id, connection=current_app.redis)
        except (redis.exceptions.RedisError, rq.exceptions.NoSuchJobError):
            return None
        return rq_job

    def get_progress(self):
        job = self.get_rq_job()
        return job.meta.get('progress', 0) if job is not None else 100


class Event(PaginatedAPIMixin, db.Model):
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    title: so.Mapped[str] = so.mapped_column(sa.String(120))
    starts_at: so.Mapped[datetime] = so.mapped_column(index=True)
    location: so.Mapped[str] = so.mapped_column(sa.String(200))
    description: so.Mapped[Optional[str]] = so.mapped_column(sa.String(500))
    user_id: so.Mapped[int] = so.mapped_column(sa.ForeignKey(User.id),
                                               index=True)

    author: so.Mapped[User] = so.relationship(back_populates='events')
    rsvps: so.Mapped[list['Rsvp']] = so.relationship(
        back_populates='event', cascade='all, delete-orphan')

    def __repr__(self):
        return '<Event {}>'.format(self.title)

    def is_upcoming(self):
        return self.starts_at > naive_utcnow()

    def going_count(self):
        query = sa.select(sa.func.count()).select_from(Rsvp).where(
            Rsvp.event_id == self.id, Rsvp.status == RSVP_GOING)
        return db.session.scalar(query)

    def rsvp_of(self, user):
        return db.session.scalar(sa.select(Rsvp).where(
            Rsvp.event_id == self.id, Rsvp.user_id == user.id))

    def attendees_select(self):
        return (
            sa.select(User)
            .join(Rsvp, Rsvp.user_id == User.id)
            .where(Rsvp.event_id == self.id, Rsvp.status == RSVP_GOING)
            .order_by(User.username)
        )

    def set_rsvp(self, user, status):
        """Create or change the user's RSVP and commit it.

        Two first-time RSVPs by the same user can race past rsvp_of(); the
        loser hits the unique constraint, so it rolls back and updates the
        row the winner created.
        """
        if status not in RSVP_STATUSES:
            raise ValueError(f'invalid RSVP status: {status!r}')
        if not self.is_upcoming():
            raise PastEventError(f'{self!r} has already started')
        rsvp = self.rsvp_of(user)
        if rsvp is None:
            rsvp = Rsvp(event=self, user=user, status=status)
            db.session.add(rsvp)
            try:
                db.session.commit()
                return rsvp
            except sa.exc.IntegrityError:
                db.session.rollback()
                rsvp = self.rsvp_of(user)
                if rsvp is None:
                    raise
        rsvp.status = status
        db.session.commit()
        return rsvp

    def clear_rsvp(self, user):
        """Withdraw the user's RSVP and commit; False if they had none."""
        if not self.is_upcoming():
            raise PastEventError(f'{self!r} has already started')
        result = db.session.execute(sa.delete(Rsvp).where(
            Rsvp.event_id == self.id, Rsvp.user_id == user.id))
        db.session.commit()
        return result.rowcount > 0

    def to_dict(self, going_count=None):
        if going_count is None:
            going_count = self.going_count()
        return {
            'id': self.id,
            'title': self.title,
            'starts_at': self.starts_at.replace(
                tzinfo=timezone.utc).isoformat(),
            'location': self.location,
            'description': self.description or None,
            'author': {
                'id': self.user_id,
                'username': self.author.username
            },
            'going_count': going_count,
            '_links': {
                'attendees': url_for('api.get_event_attendees', id=self.id),
                'rsvp': url_for('api.rsvp_event', id=self.id)
            }
        }

    @staticmethod
    def to_collection_dict(query, page, per_page, endpoint, **kwargs):
        # Same shape as PaginatedAPIMixin, but the going counts for the whole
        # page come from one grouped query rather than one query per event.
        resources = db.paginate(query, page=page, per_page=per_page,
                                error_out=False)
        counts = going_counts(event.id for event in resources.items)
        return {
            'items': [event.to_dict(going_count=counts[event.id])
                      for event in resources.items],
            '_meta': {
                'page': page,
                'per_page': per_page,
                'total_pages': resources.pages,
                'total_items': resources.total
            },
            '_links': {
                'self': url_for(endpoint, page=page, per_page=per_page,
                                **kwargs),
                'next': url_for(endpoint, page=page + 1, per_page=per_page,
                                **kwargs) if resources.has_next else None,
                'prev': url_for(endpoint, page=page - 1, per_page=per_page,
                                **kwargs) if resources.has_prev else None
            }
        }


class Rsvp(db.Model):
    __tablename__ = 'rsvp'
    __table_args__ = (
        sa.UniqueConstraint('event_id', 'user_id', name='uq_rsvp_event_user'),
    )

    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    event_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(Event.id, ondelete='CASCADE'), index=True)
    user_id: so.Mapped[int] = so.mapped_column(sa.ForeignKey(User.id),
                                               index=True)
    status: so.Mapped[str] = so.mapped_column(sa.String(10))

    event: so.Mapped[Event] = so.relationship(back_populates='rsvps')
    user: so.Mapped[User] = so.relationship()

    def __repr__(self):
        return '<Rsvp {} {} {}>'.format(self.event_id, self.user_id,
                                        self.status)


def going_counts(event_ids):
    event_ids = list(event_ids)
    if not event_ids:
        return {}
    query = (
        sa.select(Rsvp.event_id, sa.func.count())
        .where(Rsvp.event_id.in_(event_ids), Rsvp.status == RSVP_GOING)
        .group_by(Rsvp.event_id)
    )
    counts = dict(db.session.execute(query).tuples().all())
    return {event_id: counts.get(event_id, 0) for event_id in event_ids}


class Bookmark(db.Model):
    __tablename__ = 'bookmark'
    __table_args__ = (
        sa.UniqueConstraint('user_id', 'post_id',
                            name='uq_bookmark_user_post'),
    )

    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    user_id: so.Mapped[int] = so.mapped_column(sa.ForeignKey(User.id),
                                               index=True)
    post_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(Post.id, ondelete='CASCADE'), index=True)
    timestamp: so.Mapped[datetime] = so.mapped_column(
        default=lambda: datetime.now(timezone.utc))

    user: so.Mapped[User] = so.relationship()
    post: so.Mapped[Post] = so.relationship()

    def __repr__(self):
        return '<Bookmark {} {}>'.format(self.user_id, self.post_id)


def bookmarked_post_ids(user, post_ids):
    post_ids = list(post_ids)
    if not post_ids:
        return set()
    query = sa.select(Bookmark.post_id).where(
        Bookmark.user_id == user.id, Bookmark.post_id.in_(post_ids))
    return set(db.session.scalars(query))


class Report(PaginatedAPIMixin, db.Model):
    __tablename__ = 'report'
    __table_args__ = (
        sa.UniqueConstraint('reporter_id', 'post_id',
                            name='uq_report_reporter_post'),
    )

    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    post_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(Post.id, ondelete='CASCADE'), index=True)
    reporter_id: so.Mapped[int] = so.mapped_column(sa.ForeignKey(User.id),
                                                   index=True)
    reason: so.Mapped[str] = so.mapped_column(sa.String(20))
    note: so.Mapped[Optional[str]] = so.mapped_column(sa.String(300))
    status: so.Mapped[str] = so.mapped_column(
        sa.String(10), default=REPORT_OPEN, server_default=REPORT_OPEN)
    timestamp: so.Mapped[datetime] = so.mapped_column(
        default=lambda: datetime.now(timezone.utc))

    post: so.Mapped[Post] = so.relationship()
    reporter: so.Mapped[User] = so.relationship()

    def __repr__(self):
        return '<Report {} {}>'.format(self.reporter_id, self.post_id)

    @classmethod
    def open_select(cls):
        return (
            sa.select(cls)
            .where(cls.status == REPORT_OPEN)
            .order_by(cls.timestamp, cls.id)
        )

    def hide(self):
        """Hide the reported post and commit.

        Every open report on the post is resolved as hidden, this one
        included. The post row is touched first, so two moderators hiding the
        same post queue up on it and the loser finds this report resolved.
        """
        db.session.execute(
            sa.update(Post).where(Post.id == self.post_id).values(hidden=True))
        self._resolve(REPORT_HIDDEN)
        db.session.execute(
            sa.update(Report)
            .where(Report.post_id == self.post_id,
                   Report.status == REPORT_OPEN)
            .values(status=REPORT_HIDDEN))
        db.session.commit()

    def dismiss(self):
        """Dismiss only this report and commit; the post stays as it was."""
        self._resolve(REPORT_DISMISSED)
        db.session.commit()

    def _resolve(self, status):
        # The status guard in the UPDATE is what lets only one of two
        # moderators resolve the same report.
        result = db.session.execute(
            sa.update(Report)
            .where(Report.id == self.id, Report.status == REPORT_OPEN)
            .values(status=status))
        if result.rowcount == 0:
            db.session.rollback()
            raise ReportResolvedError(
                f'report {self.id} has already been resolved')

    def to_dict(self):
        return {
            'id': self.id,
            'post': {
                'id': self.post.id,
                'body': self.post.body,
                'author': {
                    'id': self.post.author.id,
                    'username': self.post.author.username,
                },
            },
            'reporter': {
                'id': self.reporter.id,
                'username': self.reporter.username,
            },
            'reason': self.reason,
            'note': self.note,
            'status': self.status,
            'timestamp': self.timestamp.replace(
                tzinfo=timezone.utc).isoformat(),
        }
