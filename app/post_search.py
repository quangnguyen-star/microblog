from dataclasses import dataclass
from datetime import date, datetime, time
import re
from typing import Optional
import sqlalchemy as sa
from app import db
from app.models import Post, User, followers

MAX_QUERY_LENGTH = 200
MAX_PAGE = 1_000_000
LIKE_ESCAPE = '/'
DATE_FORMAT = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}')

MSG_BLANK_QUERY = 'Please enter keywords.'
MSG_QUERY_TOO_LONG = 'Keywords must be at most 200 characters.'
MSG_BAD_DATE = 'Please enter a valid date.'
MSG_DATE_RANGE = 'The to-date must not be before the from-date.'
MSG_UNKNOWN_AUTHOR = 'No user with that username.'


class SearchError(Exception):
    """A search parameter is invalid; field names the offending parameter."""

    def __init__(self, field, message):
        super().__init__(message)
        self.field = field
        self.message = message


@dataclass(frozen=True)
class SearchCriteria:
    q: str
    keywords: tuple[str, ...]
    author: Optional[str] = None
    author_id: Optional[int] = None
    date_from: Optional[date] = None
    date_to: Optional[date] = None
    followed: bool = False
    page: int = 1


def parse_date(field, value):
    value = (value or '').strip()
    if not value:
        return None
    if not DATE_FORMAT.fullmatch(value):
        raise SearchError(field, MSG_BAD_DATE)
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise SearchError(field, MSG_BAD_DATE)


def parse_page(value):
    try:
        page = int(value)
    except (TypeError, ValueError):
        return 1
    return min(max(page, 1), MAX_PAGE)


def parse_search_args(args):
    q = (args.get('q') or '').strip()
    if not q:
        raise SearchError('q', MSG_BLANK_QUERY)
    if len(q) > MAX_QUERY_LENGTH:
        raise SearchError('q', MSG_QUERY_TOO_LONG)
    date_from = parse_date('from', args.get('from'))
    date_to = parse_date('to', args.get('to'))
    if date_from and date_to and date_to < date_from:
        raise SearchError('to', MSG_DATE_RANGE)
    author = (args.get('author') or '').strip() or None
    author_id = None
    if author:
        author_id = db.session.scalar(
            sa.select(User.id).where(User.username == author))
        if author_id is None:
            raise SearchError('author', MSG_UNKNOWN_AUTHOR)
    return SearchCriteria(
        q=q, keywords=tuple(q.split()), author=author, author_id=author_id,
        date_from=date_from, date_to=date_to,
        followed=args.get('followed') == '1',
        page=parse_page(args.get('page')))


def like_pattern(word):
    escaped = (word.replace(LIKE_ESCAPE, LIKE_ESCAPE * 2)
               .replace('%', LIKE_ESCAPE + '%')
               .replace('_', LIKE_ESCAPE + '_'))
    return f'%{escaped}%'


def search_query(criteria, viewer):
    query = sa.select(Post).where(Post.visible_to(viewer))
    for word in criteria.keywords:
        query = query.where(
            Post.body.ilike(like_pattern(word), escape=LIKE_ESCAPE))
    if criteria.author_id is not None:
        query = query.where(Post.user_id == criteria.author_id)
    if criteria.date_from is not None:
        query = query.where(
            Post.timestamp >= datetime.combine(criteria.date_from, time.min))
    if criteria.date_to is not None:
        query = query.where(
            Post.timestamp <= datetime.combine(criteria.date_to, time.max))
    if criteria.followed:
        query = query.where(Post.user_id.in_(
            sa.select(followers.c.followed_id).where(
                followers.c.follower_id == viewer.id)))
    return query.order_by(Post.timestamp.desc(), Post.id.desc())
