#!/usr/bin/env python
from base64 import b64encode
from datetime import date, datetime, timezone, timedelta
from urllib.parse import urlsplit, parse_qs
import unittest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from app import create_app, db
from app.models import User, Post, Event
from app.post_search import SearchError, parse_search_args, search_query
from config import Config


class TestConfig(Config):
    TESTING = True
    SQLALCHEMY_DATABASE_URI = 'sqlite://'


class UserModelCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def test_password_hashing(self):
        u = User(username='susan', email='susan@example.com')
        u.set_password('cat')
        self.assertFalse(u.check_password('dog'))
        self.assertTrue(u.check_password('cat'))

    def test_avatar(self):
        u = User(username='john', email='john@example.com')
        self.assertEqual(u.avatar(128), ('https://www.gravatar.com/avatar/'
                                         'd4c74594d841139328695756648b6bd6'
                                         '?d=identicon&s=128'))

    def test_follow(self):
        u1 = User(username='john', email='john@example.com')
        u2 = User(username='susan', email='susan@example.com')
        db.session.add(u1)
        db.session.add(u2)
        db.session.commit()
        following = db.session.scalars(u1.following.select()).all()
        followers = db.session.scalars(u2.followers.select()).all()
        self.assertEqual(following, [])
        self.assertEqual(followers, [])

        u1.follow(u2)
        db.session.commit()
        self.assertTrue(u1.is_following(u2))
        self.assertEqual(u1.following_count(), 1)
        self.assertEqual(u2.followers_count(), 1)
        u1_following = db.session.scalars(u1.following.select()).all()
        u2_followers = db.session.scalars(u2.followers.select()).all()
        self.assertEqual(u1_following[0].username, 'susan')
        self.assertEqual(u2_followers[0].username, 'john')

        u1.unfollow(u2)
        db.session.commit()
        self.assertFalse(u1.is_following(u2))
        self.assertEqual(u1.following_count(), 0)
        self.assertEqual(u2.followers_count(), 0)

    def test_follow_posts(self):
        # create four users
        u1 = User(username='john', email='john@example.com')
        u2 = User(username='susan', email='susan@example.com')
        u3 = User(username='mary', email='mary@example.com')
        u4 = User(username='david', email='david@example.com')
        db.session.add_all([u1, u2, u3, u4])

        # create four posts
        now = datetime.now(timezone.utc)
        p1 = Post(body="post from john", author=u1,
                  timestamp=now + timedelta(seconds=1))
        p2 = Post(body="post from susan", author=u2,
                  timestamp=now + timedelta(seconds=4))
        p3 = Post(body="post from mary", author=u3,
                  timestamp=now + timedelta(seconds=3))
        p4 = Post(body="post from david", author=u4,
                  timestamp=now + timedelta(seconds=2))
        db.session.add_all([p1, p2, p3, p4])
        db.session.commit()

        # setup the followers
        u1.follow(u2)  # john follows susan
        u1.follow(u4)  # john follows david
        u2.follow(u3)  # susan follows mary
        u3.follow(u4)  # mary follows david
        db.session.commit()

        # check the following posts of each user
        f1 = db.session.scalars(u1.following_posts()).all()
        f2 = db.session.scalars(u2.following_posts()).all()
        f3 = db.session.scalars(u3.following_posts()).all()
        f4 = db.session.scalars(u4.following_posts()).all()
        self.assertEqual(f1, [p2, p4, p1])
        self.assertEqual(f2, [p2, p3])
        self.assertEqual(f3, [p3, p4])
        self.assertEqual(f4, [p4])


class EventModelCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def test_event_table_columns(self):
        table = db.metadata.tables['event']
        self.assertEqual(
            set(table.columns.keys()),
            {'id', 'title', 'starts_at', 'location', 'description',
             'user_id'})
        for name in ['id', 'title', 'starts_at', 'location', 'user_id']:
            self.assertFalse(table.columns[name].nullable, name)
        self.assertTrue(table.columns['description'].nullable)
        self.assertEqual(table.columns['title'].type.length, 120)
        self.assertEqual(table.columns['location'].type.length, 200)
        self.assertEqual(table.columns['description'].type.length, 500)
        indexed = {col.name for index in table.indexes
                   for col in index.columns}
        self.assertEqual(indexed, {'starts_at', 'user_id'})

    def test_event_round_trip(self):
        u = User(username='john', email='john@example.com')
        starts_at = datetime(2030, 5, 17, 18, 30)
        e = Event(title='Meetup', starts_at=starts_at, location='Town Hall',
                  description='Bring a friend', author=u)
        db.session.add_all([u, e])
        db.session.commit()
        db.session.expire_all()

        events = db.session.scalars(u.events.select()).all()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].title, 'Meetup')
        self.assertEqual(events[0].starts_at, starts_at)
        self.assertEqual(events[0].location, 'Town Hall')
        self.assertEqual(events[0].description, 'Bring a friend')
        self.assertEqual(events[0].user_id, u.id)
        self.assertEqual(events[0].author.username, 'john')

    def test_event_description_is_optional(self):
        u = User(username='susan', email='susan@example.com')
        e = Event(title='Walk', starts_at=datetime(2030, 6, 1, 9, 0),
                  location='Park', author=u)
        db.session.add_all([u, e])
        db.session.commit()
        self.assertIsNone(db.session.get(Event, e.id).description)

    def test_events_belong_to_their_author(self):
        u1 = User(username='john', email='john@example.com')
        u2 = User(username='susan', email='susan@example.com')
        e1 = Event(title='One', starts_at=datetime(2030, 1, 1, 12, 0),
                   location='A', author=u1)
        e2 = Event(title='Two', starts_at=datetime(2030, 1, 2, 12, 0),
                   location='B', author=u2)
        db.session.add_all([u1, u2, e1, e2])
        db.session.commit()
        self.assertEqual(db.session.scalars(u1.events.select()).all(), [e1])
        self.assertEqual(db.session.scalars(u2.events.select()).all(), [e2])


class EventRouteTestConfig(TestConfig):
    WTF_CSRF_ENABLED = False


class EventRouteCase(unittest.TestCase):
    """Requests run in their own app contexts: Flask-Login keeps the current
    user on ``g``, so a context pushed for the whole test would leak one
    client's identity into the next request."""

    def setUp(self):
        self.app = create_app(EventRouteTestConfig)
        with self.app.app_context():
            db.create_all()
            for username in ['john', 'susan']:
                u = User(username=username, email=username + '@example.com')
                u.set_password('cat')
                db.session.add(u)
            db.session.commit()
        self.client = self.login('john')

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def login(self, username):
        client = self.app.test_client()
        response = client.post('/auth/login', data={
            'username': username, 'password': 'cat'})
        self.assertEqual(response.status_code, 302)
        return client

    @staticmethod
    def utcnow():
        return datetime.now(timezone.utc).replace(tzinfo=None)

    def future(self, **delta):
        return self.utcnow().replace(second=0, microsecond=0) + \
            timedelta(**delta)

    @staticmethod
    def stamp(moment):
        return moment.strftime('%Y-%m-%dT%H:%M')

    def add_event(self, title, starts_at, author='john', **kwargs):
        with self.app.app_context():
            user = db.session.scalar(
                sa.select(User).where(User.username == author))
            e = Event(title=title, starts_at=starts_at, location='Town Hall',
                      author=user, **kwargs)
            db.session.add(e)
            db.session.commit()
            return e.id

    def stored_events(self):
        with self.app.app_context():
            return [{'id': e.id, 'title': e.title, 'starts_at': e.starts_at,
                     'location': e.location, 'description': e.description,
                     'author': e.author.username}
                    for e in db.session.scalars(
                        sa.select(Event).order_by(Event.id))]

    def valid_data(self, **overrides):
        data = {'title': 'Meetup',
                'starts_at': self.stamp(self.future(days=7)),
                'location': 'Town Hall', 'description': 'Bring a friend'}
        data.update(overrides)
        return data

    def test_anonymous_is_sent_to_login(self):
        client = self.app.test_client()
        response = client.get('/events')
        self.assertEqual(response.status_code, 302)
        location = urlsplit(response.headers['Location'])
        self.assertEqual(location.path, '/auth/login')
        self.assertEqual(parse_qs(location.query)['next'], ['/events'])

        event_id = self.add_event('Meetup', self.future(days=1))
        response = client.post('/events/{}/delete'.format(event_id))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(urlsplit(response.headers['Location']).path,
                         '/auth/login')
        self.assertEqual(len(self.stored_events()), 1)

    def test_anonymous_pages_have_no_events_link(self):
        response = self.app.test_client().get('/auth/login')
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b'/events', response.data)

    def test_signed_in_sees_nav_link_form_and_list(self):
        response = self.client.get('/events')
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn('href="/events"', body)
        self.assertIn('Date and time (UTC)', body)
        self.assertIn('type="datetime-local"', body)
        self.assertIn('Upcoming events', body)
        index = self.client.get('/index')
        self.assertIn('href="/events"', index.get_data(as_text=True))

    def test_rejected_submissions_create_nothing(self):
        cases = [
            ('blank title', {'title': ''}, 'Please enter a title.'),
            ('long title', {'title': 'a' * 121},
             'Title must be at most 120 characters.'),
            ('whitespace title', {'title': '   '}, 'Please enter a title.'),
            ('blank location', {'location': ''},
             'Please enter a location.'),
            ('long location', {'location': 'a' * 201},
             'Location must be at most 200 characters.'),
            ('long description', {'description': 'a' * 501},
             'Description must be at most 500 characters.'),
            ('blank date', {'starts_at': ''},
             'Please choose a date and time.'),
            ('malformed date', {'starts_at': 'next tuesday'},
             'Not a valid datetime value.'),
            ('past date', {'starts_at': self.stamp(self.future(days=-1))},
             'Please choose a date and time in the future.'),
            ('now', {'starts_at': self.stamp(self.utcnow())},
             'Please choose a date and time in the future.'),
        ]
        for name, overrides, message in cases:
            with self.subTest(name):
                response = self.client.post(
                    '/events', data=self.valid_data(**overrides))
                self.assertEqual(response.status_code, 200)
                self.assertIn(message, response.get_data(as_text=True))
                self.assertEqual(self.stored_events(), [])

    def test_limits_are_inclusive(self):
        response = self.client.post('/events', data=self.valid_data(
            title='t' * 120, location='l' * 200, description='d' * 500))
        self.assertEqual(response.status_code, 302)
        [e] = self.stored_events()
        self.assertEqual(len(e['title']), 120)
        self.assertEqual(len(e['location']), 200)
        self.assertEqual(len(e['description']), 500)

    def test_valid_post_creates_event_and_redirects(self):
        data = self.valid_data()
        response = self.client.post('/events', data=data)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(urlsplit(response.headers['Location']).path,
                         '/events')
        [e] = self.stored_events()
        self.assertEqual(e['author'], 'john')
        self.assertEqual(e['title'], 'Meetup')
        self.assertEqual(self.stamp(e['starts_at']), data['starts_at'])

        response = self.client.get('/events')
        body = response.get_data(as_text=True)
        self.assertIn('Your event has been created.', body)
        self.assertIn('Meetup', body)
        self.assertIn(e['starts_at'].strftime('%Y-%m-%d %H:%M') + ' UTC', body)
        self.assertIn('Bring a friend', body)
        self.assertIn('href="/user/john"', body)

    def test_blank_description_is_stored_as_none(self):
        self.client.post('/events', data=self.valid_data(description='  '))
        [e] = self.stored_events()
        self.assertIsNone(e['description'])

    def test_list_is_upcoming_only_and_soonest_first(self):
        self.add_event('Later gathering', self.future(days=3))
        self.add_event('Bygone gathering', self.future(days=-2))
        self.add_event('Sooner gathering', self.future(days=1))
        body = self.client.get('/events').get_data(as_text=True)
        self.assertNotIn('Bygone gathering', body)
        self.assertLess(body.index('Sooner gathering'),
                        body.index('Later gathering'))

    def test_list_breaks_ties_by_id(self):
        starts_at = self.future(days=2)
        self.add_event('First added', starts_at)
        self.add_event('Second added', starts_at)
        body = self.client.get('/events').get_data(as_text=True)
        self.assertLess(body.index('First added'), body.index('Second added'))

    def test_html_in_title_is_escaped(self):
        self.add_event('<b>bold</b>', self.future(days=1),
                       description='<i>sly</i>')
        body = self.client.get('/events').get_data(as_text=True)
        self.assertIn('&lt;b&gt;bold&lt;/b&gt;', body)
        self.assertIn('&lt;i&gt;sly&lt;/i&gt;', body)
        self.assertNotIn('<b>bold</b>', body)
        self.assertNotIn('<i>sly</i>', body)

    def test_empty_state(self):
        self.add_event('Bygone gathering', self.future(days=-1))
        body = self.client.get('/events').get_data(as_text=True)
        self.assertIn('No upcoming events yet. Create the first one above.',
                      body)
        self.assertNotIn('list-group', body)

    def test_pagination(self):
        start = self.future(days=1)
        for i in range(1, 27):
            self.add_event('Event {:02d}'.format(i),
                           start + timedelta(minutes=i))
        page1 = self.client.get('/events').get_data(as_text=True)
        self.assertEqual(page1.count('data-testid="event-'), 25)
        self.assertIn('Event 25', page1)
        self.assertNotIn('Event 26', page1)
        self.assertIn('/events?page=2', page1)

        page2 = self.client.get('/events?page=2').get_data(as_text=True)
        self.assertEqual(page2.count('data-testid="event-'), 1)
        self.assertIn('Event 26', page2)
        self.assertNotIn('Event 01', page2)

    def test_author_can_delete_own_event(self):
        event_id = self.add_event('Meetup', self.future(days=1))
        response = self.client.post('/events/{}/delete'.format(event_id),
                                    follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('Your event has been deleted.',
                      response.get_data(as_text=True))
        self.assertEqual(self.stored_events(), [])

    def test_other_user_cannot_delete_event(self):
        event_id = self.add_event('Meetup', self.future(days=1),
                                  author='susan')
        response = self.client.post('/events/{}/delete'.format(event_id))
        self.assertEqual(response.status_code, 403)
        self.assertEqual([e['id'] for e in self.stored_events()], [event_id])

    def test_delete_unknown_event_is_404(self):
        response = self.client.post('/events/999/delete')
        self.assertEqual(response.status_code, 404)

    def test_delete_requires_post(self):
        event_id = self.add_event('Meetup', self.future(days=1))
        response = self.client.get('/events/{}/delete'.format(event_id))
        self.assertEqual(response.status_code, 405)
        self.assertEqual([e['id'] for e in self.stored_events()], [event_id])

    def test_delete_button_only_for_the_author(self):
        mine = self.add_event('Mine', self.future(days=1))
        theirs = self.add_event('Theirs', self.future(days=2),
                                author='susan')
        body = self.client.get('/events').get_data(as_text=True)
        self.assertIn('data-testid="delete-event-{}"'.format(mine), body)
        self.assertIn('data-testid="event-{}"'.format(theirs), body)
        self.assertNotIn('data-testid="delete-event-{}"'.format(theirs), body)


class PostSearchCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.john = User(username='john', email='john@example.com')
        self.susan = User(username='susan', email='susan@example.com')
        self.mary = User(username='mary', email='mary@example.com')
        db.session.add_all([self.john, self.susan, self.mary])
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def add_post(self, author, body, timestamp=datetime(2026, 12, 4, 10, 0)):
        post = Post(body=body, author=author, timestamp=timestamp)
        db.session.add(post)
        db.session.commit()
        return post

    def search(self, args, viewer=None):
        criteria = parse_search_args(args)
        query = search_query(criteria, viewer or self.john)
        return [post.body for post in db.session.scalars(query)]

    def assertSearchError(self, args, field, message):
        with self.assertRaises(SearchError) as caught:
            parse_search_args(args)
        self.assertEqual(caught.exception.field, field)
        self.assertEqual(caught.exception.message, message)

    def test_keywords_match_in_any_order_ignoring_case(self):
        self.add_post(self.john, 'Coffee morning')
        self.add_post(self.susan, 'MORNING coffee!')
        self.add_post(self.mary, 'tea')
        self.assertCountEqual(self.search({'q': 'coffee morning'}),
                              ['Coffee morning', 'MORNING coffee!'])

    def test_every_keyword_must_appear(self):
        self.add_post(self.john, 'Coffee morning')
        self.add_post(self.john, 'Coffee only')
        self.assertEqual(self.search({'q': 'morning coffee'}),
                         ['Coffee morning'])

    def test_keywords_are_substrings_split_on_any_whitespace(self):
        self.add_post(self.john, 'Cappuccino for breakfast')
        self.add_post(self.john, 'Cappuccino only')
        self.assertEqual(self.search({'q': '  ccino \t  break '}),
                         ['Cappuccino for breakfast'])

    def test_percent_matches_only_literal_percent(self):
        self.add_post(self.john, '50% off')
        self.add_post(self.john, 'fifty off')
        self.assertEqual(self.search({'q': '%'}), ['50% off'])

    def test_underscore_matches_only_literal_underscore(self):
        self.add_post(self.john, 'snake_case')
        self.add_post(self.john, 'snakexcase')
        self.assertEqual(self.search({'q': '_'}), ['snake_case'])

    def test_backslash_matches_only_literal_backslash(self):
        self.add_post(self.john, 'C:\\temp')
        self.add_post(self.john, 'plain')
        self.assertEqual(self.search({'q': '\\'}), ['C:\\temp'])

    def test_slash_matches_only_literal_slash(self):
        self.add_post(self.john, 'a/b')
        self.add_post(self.john, 'ab')
        self.assertEqual(self.search({'q': '/'}), ['a/b'])

    def test_case_insensitive_like_on_postgresql(self):
        criteria = parse_search_args({'q': 'coffee'})
        sql = str(search_query(criteria, self.john).compile(
            dialect=postgresql.dialect()))
        self.assertIn('ILIKE', sql)

    def test_author_filter_is_exact(self):
        self.add_post(self.john, 'hello from john')
        self.add_post(self.susan, 'hello from susan')
        self.assertEqual(self.search({'q': 'hello', 'author': 'susan'}),
                         ['hello from susan'])
        self.assertCountEqual(self.search({'q': 'hello', 'author': ' '}),
                              ['hello from john', 'hello from susan'])

    def test_to_date_includes_the_whole_day(self):
        self.add_post(self.john, 'post late', datetime(2026, 12, 4, 23, 59))
        self.add_post(self.john, 'post next day', datetime(2026, 12, 5, 0, 0))
        self.assertEqual(self.search({'q': 'post', 'to': '2026-12-04'}),
                         ['post late'])

    def test_from_date_is_inclusive_from_midnight(self):
        self.add_post(self.john, 'post early', datetime(2026, 12, 4, 0, 0))
        self.add_post(self.john, 'post day before',
                      datetime(2026, 12, 3, 23, 59))
        self.assertEqual(self.search({'q': 'post', 'from': '2026-12-04'}),
                         ['post early'])

    def test_from_equal_to_is_a_single_day(self):
        self.add_post(self.john, 'post day before',
                      datetime(2026, 12, 3, 23, 59))
        self.add_post(self.john, 'post morning', datetime(2026, 12, 4, 0, 0))
        self.add_post(self.john, 'post evening', datetime(2026, 12, 4, 23, 59))
        self.add_post(self.john, 'post day after', datetime(2026, 12, 5, 0, 0))
        self.assertEqual(
            self.search({'q': 'post', 'from': '2026-12-04',
                         'to': '2026-12-04'}),
            ['post evening', 'post morning'])

    def test_blank_dates_are_ignored(self):
        self.add_post(self.john, 'any date')
        self.assertEqual(self.search({'q': 'any', 'from': '', 'to': ' '}),
                         ['any date'])

    def test_followed_excludes_the_viewers_own_posts(self):
        self.john.follow(self.susan)
        db.session.commit()
        self.add_post(self.john, 'hello from john')
        self.add_post(self.susan, 'hello from susan')
        self.add_post(self.mary, 'hello from mary')
        self.assertEqual(self.search({'q': 'hello', 'followed': '1'}),
                         ['hello from susan'])
        self.assertCountEqual(self.search({'q': 'hello', 'followed': '0'}),
                              ['hello from john', 'hello from susan',
                               'hello from mary'])

    def test_followed_with_author_filter(self):
        self.john.follow(self.susan)
        db.session.commit()
        self.add_post(self.susan, 'hello from susan')
        self.add_post(self.mary, 'hello from mary')
        self.assertEqual(
            self.search({'q': 'hello', 'followed': '1', 'author': 'mary'}),
            [])

    def test_results_are_newest_first_with_id_tiebreak(self):
        same = datetime(2026, 12, 4, 10, 0)
        self.add_post(self.john, 'post old', datetime(2026, 12, 1, 10, 0))
        self.add_post(self.john, 'post tie first', same)
        self.add_post(self.john, 'post tie second', same)
        self.add_post(self.john, 'post newest', datetime(2026, 12, 5, 10, 0))
        self.assertEqual(self.search({'q': 'post'}),
                         ['post newest', 'post tie second', 'post tie first',
                          'post old'])

    def test_results_are_not_capped(self):
        for i in range(30):
            self.add_post(self.john, 'bulk post {}'.format(i))
        self.assertEqual(len(self.search({'q': 'bulk'})), 30)

    def test_blank_keywords_are_rejected(self):
        message = 'Please enter keywords.'
        self.assertSearchError({}, 'q', message)
        self.assertSearchError({'q': ''}, 'q', message)
        self.assertSearchError({'q': '  \t '}, 'q', message)

    def test_keywords_are_capped_at_200_characters(self):
        self.assertSearchError({'q': 'a' * 201}, 'q',
                               'Keywords must be at most 200 characters.')
        self.assertEqual(parse_search_args({'q': 'a' * 200}).q, 'a' * 200)

    def test_invalid_dates_are_rejected(self):
        message = 'Please enter a valid date.'
        for value in ['yesterday', '2026-13-01', '2026-02-30', '2026-1-4',
                      '20261204', '2026-12-04T10:00']:
            self.assertSearchError({'q': 'a', 'from': value}, 'from',
                                   message)
            self.assertSearchError({'q': 'a', 'to': value}, 'to', message)

    def test_to_before_from_is_rejected(self):
        self.assertSearchError({'q': 'a', 'from': '2026-12-05',
                                'to': '2026-12-04'}, 'to',
                               'The to-date must not be before the '
                               'from-date.')

    def test_unknown_author_is_rejected(self):
        self.assertSearchError({'q': 'a', 'author': 'nobody'}, 'author',
                               'No user with that username.')

    def test_validation_order_is_q_from_to_range_author(self):
        self.assertSearchError({'q': '', 'from': 'bad', 'author': 'nobody'},
                               'q', 'Please enter keywords.')
        self.assertSearchError({'q': 'a', 'from': 'bad', 'to': 'bad'},
                               'from', 'Please enter a valid date.')
        self.assertSearchError({'q': 'a', 'to': 'bad', 'author': 'nobody'},
                               'to', 'Please enter a valid date.')
        self.assertSearchError({'q': 'a', 'from': '2026-12-05',
                                'to': '2026-12-04', 'author': 'nobody'},
                               'to', 'The to-date must not be before the '
                               'from-date.')

    def test_parsed_criteria(self):
        criteria = parse_search_args({
            'q': ' Coffee  morning ', 'author': 'susan',
            'from': '2026-12-01', 'to': '2026-12-04', 'followed': '1',
            'page': '3'})
        self.assertEqual(criteria.q, 'Coffee  morning')
        self.assertEqual(criteria.keywords, ('Coffee', 'morning'))
        self.assertEqual(criteria.author, 'susan')
        self.assertEqual(criteria.author_id, self.susan.id)
        self.assertEqual(criteria.date_from, date(2026, 12, 1))
        self.assertEqual(criteria.date_to, date(2026, 12, 4))
        self.assertTrue(criteria.followed)
        self.assertEqual(criteria.page, 3)

    def test_parsed_defaults(self):
        criteria = parse_search_args({'q': 'coffee'})
        self.assertIsNone(criteria.author)
        self.assertIsNone(criteria.author_id)
        self.assertIsNone(criteria.date_from)
        self.assertIsNone(criteria.date_to)
        self.assertFalse(criteria.followed)
        self.assertEqual(criteria.page, 1)

    def test_page_falls_back_to_the_first_page(self):
        for value in ['abc', '', '0', '-2']:
            self.assertEqual(
                parse_search_args({'q': 'a', 'page': value}).page, 1, value)

    def test_post_to_dict(self):
        post = self.add_post(self.john, 'Coffee morning',
                             datetime(2026, 12, 4, 10, 0))
        post.language = 'en'
        db.session.commit()
        self.assertEqual(post.to_dict(), {
            'id': post.id,
            'body': 'Coffee morning',
            'timestamp': '2026-12-04T10:00:00+00:00',
            'language': 'en',
            'author': {'id': self.john.id, 'username': 'john'},
        })


class SearchRouteTestConfig(TestConfig):
    WTF_CSRF_ENABLED = False


class SearchRouteCase(unittest.TestCase):
    """Requests run in their own app contexts, as in EventRouteCase."""

    def setUp(self):
        self.app = create_app(SearchRouteTestConfig)
        with self.app.app_context():
            db.create_all()
            users = {}
            for username in ['john', 'susan', 'mary']:
                users[username] = User(username=username,
                                       email=username + '@example.com')
                users[username].set_password('cat')
                db.session.add(users[username])
            db.session.commit()
            users['john'].follow(users['susan'])
            db.session.commit()
        self.client = self.login('john')

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def login(self, username):
        client = self.app.test_client()
        response = client.post('/auth/login', data={
            'username': username, 'password': 'cat'})
        self.assertEqual(response.status_code, 302)
        return client

    def add_post(self, author, body, timestamp=datetime(2026, 12, 4, 10, 0)):
        with self.app.app_context():
            user = db.session.scalar(
                sa.select(User).where(User.username == author))
            db.session.add(Post(body=body, author=user, timestamp=timestamp))
            db.session.commit()

    def get(self, query='', client=None):
        response = (client or self.client).get('/search' + query)
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    @staticmethod
    def post_count(body):
        return body.count('<span id="post')

    @staticmethod
    def followed_checked(body):
        marker = body.index(' id="search-followed"')
        return ' checked' in body[body.rindex('<input', 0, marker):
                                  body.index('>', marker)]

    @staticmethod
    def page_links(body):
        """The hrefs of the Newer and Older links, in that order."""
        return [chunk.split('"', 1)[0].replace('&amp;', '&')
                for chunk in body.split('class="page-link" href="')[1:]]

    def assertSearchError(self, query, field_testid, message):
        body = self.get(query)
        self.assertIn(message, body)
        self.assertIn('data-testid="{}-error"'.format(field_testid), body)
        self.assertNotIn('data-testid="search-count"', body)
        self.assertNotIn('data-testid="search-empty"', body)
        self.assertEqual(self.post_count(body), 0)
        return body

    def test_anonymous_is_sent_to_login(self):
        response = self.app.test_client().get('/search?q=coffee')
        self.assertEqual(response.status_code, 302)
        location = urlsplit(response.headers['Location'])
        self.assertEqual(location.path, '/auth/login')
        self.assertEqual(parse_qs(location.query)['next'],
                         ['/search?q=coffee'])

    def test_signed_in_sees_nav_link_and_blank_form(self):
        index = self.client.get('/index').get_data(as_text=True)
        self.assertIn('href="/search"', index)
        self.assertNotIn('aria-current="page" href="/search"', index)
        body = self.get()
        self.assertIn('aria-current="page" href="/search"', body)
        for testid in ['search-form', 'search-q', 'search-author',
                       'search-from', 'search-to', 'search-followed']:
            self.assertIn('data-testid="{}"'.format(testid), body)
        for absent in ['search-count', 'search-empty', 'is-invalid',
                       'invalid-feedback']:
            self.assertNotIn(absent, body)
        self.assertEqual(self.post_count(body), 0)

    def test_page_form_ids_do_not_collide_with_the_top_bar_box(self):
        body = self.get()
        self.assertEqual(body.count(' id="q"'), 1)
        for field_id in ['search-q', 'search-author', 'search-from',
                         'search-to', 'search-followed']:
            self.assertEqual(body.count(' id="{}"'.format(field_id)), 1)

    def test_top_bar_box_shows_results_with_the_count(self):
        self.add_post('susan', 'Coffee morning')
        self.add_post('mary', 'zebra tea')
        body = self.get('?q=coffee')
        self.assertIn('data-testid="search-count"', body)
        self.assertIn('1 posts found', body)
        self.assertIn('Coffee morning', body)
        self.assertNotIn('zebra tea', body)
        self.assertIn('value="coffee"', body)

    def test_keywords_narrow_the_results_newest_first(self):
        self.add_post('john', 'Coffee morning', datetime(2026, 12, 1, 8, 0))
        self.add_post('susan', 'MORNING coffee!', datetime(2026, 12, 2, 8, 0))
        self.add_post('mary', 'zebra tea')
        body = self.get('?q=morning+coffee')
        self.assertIn('2 posts found', body)
        self.assertLess(body.index('MORNING coffee!'),
                        body.index('Coffee morning'))
        self.assertNotIn('zebra tea', body)

    def test_author_filter(self):
        self.add_post('john', 'hello from john')
        self.add_post('susan', 'hello from susan')
        body = self.get('?q=hello&author=susan')
        self.assertIn('1 posts found', body)
        self.assertIn('hello from susan', body)
        self.assertNotIn('hello from john', body)
        self.assertIn('value="susan"', body)

    def test_date_filters_cover_whole_days(self):
        self.add_post('john', 'post early', datetime(2026, 12, 3, 23, 59, 59))
        self.add_post('john', 'post start', datetime(2026, 12, 4, 0, 0, 0))
        self.add_post('john', 'post end', datetime(2026, 12, 4, 23, 59, 59))
        self.add_post('john', 'post late', datetime(2026, 12, 5, 0, 0, 0))
        body = self.get('?q=post&from=2026-12-04&to=2026-12-04')
        self.assertIn('2 posts found', body)
        self.assertIn('post start', body)
        self.assertIn('post end', body)
        self.assertIn('value="2026-12-04"', body)
        body = self.get('?q=post&from=2026-12-05')
        self.assertIn('1 posts found', body)
        self.assertIn('post late', body)
        body = self.get('?q=post&to=2026-12-03')
        self.assertIn('1 posts found', body)
        self.assertIn('post early', body)

    def test_only_people_i_follow(self):
        self.add_post('john', 'hello from john')
        self.add_post('susan', 'hello from susan')
        self.add_post('mary', 'hello from mary')
        body = self.get('?q=hello&followed=1')
        self.assertIn('1 posts found', body)
        self.assertIn('hello from susan', body)
        self.assertTrue(self.followed_checked(body))
        body = self.get('?q=hello')
        self.assertIn('3 posts found', body)
        self.assertFalse(self.followed_checked(body))
        body = self.get('?q=hello&followed=0')
        self.assertIn('3 posts found', body)
        self.assertFalse(self.followed_checked(body))

    def test_no_match_shows_the_empty_state(self):
        self.add_post('susan', 'Coffee morning')
        body = self.get('?q=nothing-like-this')
        self.assertIn('0 posts found', body)
        self.assertIn('data-testid="search-empty"', body)
        self.assertIn('No posts match your search.', body)
        self.assertEqual(self.post_count(body), 0)
        self.assertNotIn('data-testid="search-empty"', self.get('?q=coffee'))

    def test_invalid_searches_rerender_the_form_with_the_pinned_message(self):
        cases = [
            ('blank q', '?q=', 'search-q', 'Please enter keywords.'),
            ('whitespace q', '?q=+++&author=susan', 'search-q',
             'Please enter keywords.'),
            ('only a page', '?page=2', 'search-q', 'Please enter keywords.'),
            ('long q', '?q=' + 'a' * 201, 'search-q',
             'Keywords must be at most 200 characters.'),
            ('to before from', '?q=hello&from=2026-12-05&to=2026-12-04',
             'search-to', 'The to-date must not be before the from-date.'),
            ('unknown author', '?q=hello&author=nobody', 'search-author',
             'No user with that username.'),
            ('malformed from', '?q=hello&from=2026-13-45', 'search-from',
             'Please enter a valid date.'),
            ('malformed to', '?q=hello&to=tomorrow', 'search-to',
             'Please enter a valid date.'),
        ]
        self.add_post('susan', 'hello there')
        for name, query, testid, message in cases:
            with self.subTest(name):
                body = self.assertSearchError(query, testid, message)
                self.assertIn('is-invalid', body)

    def test_invalid_searches_keep_the_entered_values(self):
        body = self.assertSearchError(
            '?q=hello&author=nobody&from=2026-12-05&to=2026-12-06&followed=1',
            'search-author', 'No user with that username.')
        for value in ['hello', 'nobody', '2026-12-05', '2026-12-06']:
            self.assertIn('value="{}"'.format(value), body)
        self.assertTrue(self.followed_checked(body))

    def test_pages_hold_25_and_the_links_keep_every_filter(self):
        for i in range(26):
            self.add_post('susan', 'bulk {:02d}'.format(i),
                          datetime(2026, 12, 4, 10, i))
        query = '?q=bulk&author=susan&from=2026-12-01&to=2026-12-31&followed=1'
        filters = {'q': ['bulk'], 'author': ['susan'],
                   'from': ['2026-12-01'], 'to': ['2026-12-31'],
                   'followed': ['1']}

        body = self.get(query)
        self.assertIn('26 posts found', body)
        self.assertEqual(self.post_count(body), 25)
        self.assertLess(body.index('bulk 25'), body.index('bulk 01'))
        self.assertNotIn('bulk 00', body)
        newer, older = self.page_links(body)
        self.assertEqual(newer, '#')
        self.assertEqual(parse_qs(urlsplit(older).query),
                         dict(filters, page=['2']))

        body = self.get(older[len('/search'):])
        self.assertIn('26 posts found', body)
        self.assertEqual(self.post_count(body), 1)
        self.assertIn('bulk 00', body)
        newer, older = self.page_links(body)
        self.assertEqual(older, '#')
        self.assertEqual(parse_qs(urlsplit(newer).query),
                         dict(filters, page=['1']))

    def test_junk_and_out_of_range_pages_do_not_crash(self):
        for i in range(3):
            self.add_post('susan', 'post {}'.format(i))
        for page in ['abc', '0', '-4', '']:
            with self.subTest(page):
                body = self.get('?q=post&page=' + page)
                self.assertIn('3 posts found', body)
                self.assertEqual(self.post_count(body), 3)
        body = self.get('?q=post&page=5000')
        self.assertIn('3 posts found', body)
        self.assertNotIn('data-testid="search-empty"', body)
        self.assertEqual(self.post_count(body), 0)
        newer, older = self.page_links(body)
        self.assertEqual(parse_qs(urlsplit(newer).query)['page'], ['1'])
        self.assertEqual(older, '#')
        self.assertIn('3 posts found', self.get('?q=post&page=99999999999'))

    def test_html_is_escaped(self):
        with self.app.app_context():
            db.session.add(User(username='<i>sam</i>',
                                email='sam@example.com'))
            db.session.commit()
        self.add_post('<i>sam</i>', '<b>bold</b> hello')
        body = self.get('?q=hello')
        self.assertIn('1 posts found', body)
        self.assertIn('&lt;b&gt;bold&lt;/b&gt; hello', body)
        self.assertNotIn('<b>bold</b>', body)
        self.assertIn('&lt;i&gt;sam&lt;/i&gt;', body)
        self.assertNotIn('<i>sam</i>', body)
        body = self.get('?q=%22%3E%3Cscript%3Ealert(1)%3C/script%3E')
        self.assertNotIn('<script>alert(1)</script>', body)
        self.assertIn('0 posts found', body)

    def test_elasticsearch_is_retired(self):
        class LeftoverConfig(SearchRouteTestConfig):
            ELASTICSEARCH_URL = 'http://localhost:1'

        app = create_app(LeftoverConfig)
        self.assertFalse(hasattr(app, 'elasticsearch'))
        with app.app_context():
            db.create_all()
            user = User(username='ann', email='ann@example.com')
            db.session.add(user)
            db.session.add(Post(body='still searchable', author=user))
            db.session.commit()
            criteria = parse_search_args({'q': 'searchable'})
            posts = db.session.scalars(search_query(criteria, user)).all()
            self.assertEqual([post.body for post in posts],
                             ['still searchable'])
            db.session.remove()
            db.drop_all()


class SearchApiCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.client = self.app.test_client()
        self.john = self.add_user('john')
        self.susan = self.add_user('susan')
        self.mary = self.add_user('mary')

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def add_user(self, username):
        user = User(username=username, email=username + '@example.com')
        user.set_password('test-password')
        db.session.add(user)
        db.session.commit()
        return user

    def add_post(self, author, body, timestamp=datetime(2026, 12, 4, 10, 0)):
        post = Post(body=body, author=author, timestamp=timestamp)
        db.session.add(post)
        db.session.commit()
        return post

    def auth(self, user):
        credentials = b64encode(
            (user.username + ':test-password').encode()).decode()
        response = self.client.post(
            '/api/tokens', headers={'Authorization': 'Basic ' + credentials})
        self.assertEqual(response.status_code, 200)
        return {'Authorization': 'Bearer ' + response.get_json()['token']}

    def search(self, params, user=None):
        return self.client.get('/api/posts/search', query_string=params,
                               headers=self.auth(user or self.john))

    def link_query(self, link):
        location = urlsplit(link)
        self.assertEqual(location.path, '/api/posts/search')
        return {key: value[0] for key, value in
                parse_qs(location.query).items()}

    def assertBadRequest(self, params, message):
        response = self.search(params)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json(),
                         {'error': 'Bad Request', 'message': message})

    def test_response_shape(self):
        post = self.add_post(self.susan, 'Coffee morning')
        post.language = 'en'
        db.session.commit()
        response = self.search({'q': 'coffee'})
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data['items'], [{
            'id': post.id,
            'body': 'Coffee morning',
            'timestamp': '2026-12-04T10:00:00+00:00',
            'language': 'en',
            'author': {'id': self.susan.id, 'username': 'susan'},
        }])
        self.assertEqual(data['_meta'], {
            'page': 1, 'per_page': 10, 'total_pages': 1, 'total_items': 1})
        self.assertEqual(self.link_query(data['_links']['self']),
                         {'q': 'coffee', 'page': '1', 'per_page': '10'})
        self.assertIsNone(data['_links']['next'])
        self.assertIsNone(data['_links']['prev'])

    def test_results_are_newest_first(self):
        for hour in [9, 12, 10]:
            self.add_post(self.susan, f'coffee at {hour}',
                          datetime(2026, 12, 4, hour, 0))
        data = self.search({'q': 'coffee'}).get_json()
        self.assertEqual([item['body'] for item in data['items']],
                         ['coffee at 12', 'coffee at 10', 'coffee at 9'])

    def test_paging_with_per_page(self):
        for i in range(12):
            self.add_post(self.susan, f'coffee {i}',
                          datetime(2026, 12, 4, 10, i))
        self.add_post(self.susan, 'tea')
        data = self.search({'q': 'coffee', 'per_page': 5}).get_json()
        self.assertEqual(data['_meta'], {
            'page': 1, 'per_page': 5, 'total_pages': 3, 'total_items': 12})
        self.assertEqual(len(data['items']), 5)
        self.assertIsNone(data['_links']['prev'])
        self.assertEqual(self.link_query(data['_links']['next']),
                         {'q': 'coffee', 'page': '2', 'per_page': '5'})
        last = self.search({'q': 'coffee', 'per_page': 5, 'page': 3})
        data = last.get_json()
        self.assertEqual(data['_meta']['page'], 3)
        self.assertEqual(len(data['items']), 2)
        self.assertIsNone(data['_links']['next'])
        self.assertEqual(self.link_query(data['_links']['prev']),
                         {'q': 'coffee', 'page': '2', 'per_page': '5'})

    def test_per_page_is_capped_at_100(self):
        self.add_post(self.susan, 'coffee')
        data = self.search({'q': 'coffee', 'per_page': 500}).get_json()
        self.assertEqual(data['_meta']['per_page'], 100)

    def test_junk_page_falls_back_to_the_first_page(self):
        self.add_post(self.susan, 'coffee')
        for value in ['abc', '0', '-2']:
            data = self.search({'q': 'coffee', 'page': value}).get_json()
            self.assertEqual(data['_meta']['page'], 1, value)
            self.assertEqual(len(data['items']), 1, value)

    def test_page_past_the_end_is_empty(self):
        self.add_post(self.susan, 'coffee')
        response = self.search({'q': 'coffee', 'page': 9})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['items'], [])

    def test_no_matches(self):
        self.add_post(self.susan, 'tea')
        response = self.search({'q': 'coffee'})
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data['items'], [])
        self.assertEqual(data['_meta']['total_items'], 0)
        self.assertIsNone(data['_links']['next'])
        self.assertIsNone(data['_links']['prev'])

    def test_links_carry_the_given_filters(self):
        self.john.follow(self.susan)
        db.session.commit()
        for i in range(2):
            self.add_post(self.susan, f'coffee {i}',
                          datetime(2026, 12, 4, 10, i))
        params = {'q': 'coffee', 'author': 'susan', 'from': '2026-12-01',
                  'to': '2026-12-31', 'followed': '1', 'per_page': 1}
        data = self.search(params).get_json()
        self.assertEqual(data['_meta']['total_items'], 2)
        expected = {'q': 'coffee', 'author': 'susan', 'from': '2026-12-01',
                    'to': '2026-12-31', 'followed': '1', 'per_page': '1'}
        self.assertEqual(self.link_query(data['_links']['self']),
                         {**expected, 'page': '1'})
        self.assertEqual(self.link_query(data['_links']['next']),
                         {**expected, 'page': '2'})

    def test_author_and_date_filters(self):
        self.add_post(self.susan, 'coffee early', datetime(2026, 12, 1, 8, 0))
        self.add_post(self.susan, 'coffee late', datetime(2026, 12, 20, 8, 0))
        self.add_post(self.mary, 'coffee mary', datetime(2026, 12, 20, 9, 0))
        data = self.search({'q': 'coffee', 'author': 'susan',
                            'from': '2026-12-10'}).get_json()
        self.assertEqual([item['body'] for item in data['items']],
                         ['coffee late'])

    def test_followed_returns_only_posts_by_followed_authors(self):
        self.john.follow(self.susan)
        self.mary.follow(self.john)
        db.session.commit()
        self.add_post(self.john, 'coffee from john')
        self.add_post(self.susan, 'coffee from susan')
        self.add_post(self.mary, 'coffee from mary')
        data = self.search({'q': 'coffee', 'followed': '1'}).get_json()
        self.assertEqual([item['body'] for item in data['items']],
                         ['coffee from susan'])
        data = self.search({'q': 'coffee', 'followed': '1'},
                           user=self.mary).get_json()
        self.assertEqual([item['body'] for item in data['items']],
                         ['coffee from john'])

    def test_missing_or_blank_keywords(self):
        self.assertBadRequest({}, 'Please enter keywords.')
        self.assertBadRequest({'q': '   '}, 'Please enter keywords.')

    def test_bad_date(self):
        self.assertBadRequest({'q': 'coffee', 'from': '2026-13-45'},
                              'Please enter a valid date.')
        self.assertBadRequest({'q': 'coffee', 'to': 'yesterday'},
                              'Please enter a valid date.')

    def test_to_before_from(self):
        self.assertBadRequest({'q': 'coffee', 'from': '2026-12-10',
                               'to': '2026-12-01'},
                              'The to-date must not be before the from-date.')

    def test_unknown_author(self):
        self.assertBadRequest({'q': 'coffee', 'author': 'nobody'},
                              'No user with that username.')

    def test_token_is_required(self):
        self.add_post(self.susan, 'coffee')
        response = self.client.get('/api/posts/search?q=coffee')
        self.assertEqual(response.status_code, 401)
        response = self.client.get(
            '/api/posts/search?q=coffee',
            headers={'Authorization': 'Bearer not-a-real-token'})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.get_json(), {'error': 'Unauthorized'})


if __name__ == '__main__':
    unittest.main(verbosity=2)
