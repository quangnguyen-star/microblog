#!/usr/bin/env python
from datetime import datetime, timezone, timedelta
from urllib.parse import urlsplit, parse_qs
import unittest
import sqlalchemy as sa
from app import create_app, db
from app.models import User, Post, Event
from config import Config


class TestConfig(Config):
    TESTING = True
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None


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


class LogoutRouteCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(EventRouteTestConfig)
        with self.app.app_context():
            db.create_all()
            u = User(username='john', email='john@example.com')
            u.set_password('cat')
            db.session.add(u)
            db.session.commit()
        self.client = self.app.test_client()
        response = self.client.post('/auth/login', data={
            'username': 'john', 'password': 'cat'})
        self.assertEqual(response.status_code, 302)

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def test_logout_link_is_a_post_form(self):
        body = self.client.get('/index').get_data(as_text=True)
        self.assertIn('action="/auth/logout" method="post"', body)
        self.assertNotIn('href="/auth/logout"', body)

    def test_get_does_not_sign_out(self):
        response = self.client.get('/auth/logout')
        self.assertEqual(response.status_code, 405)
        self.assertEqual(self.client.get('/index').status_code, 200)

    def test_post_signs_out(self):
        response = self.client.post('/auth/logout')
        self.assertEqual(response.status_code, 302)
        response = self.client.get('/index')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(urlsplit(response.headers['Location']).path,
                         '/auth/login')

    def test_post_without_csrf_token_does_not_sign_out(self):
        self.app.config['WTF_CSRF_ENABLED'] = True
        response = self.client.post('/auth/logout')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.client.get('/index').status_code, 200)


if __name__ == '__main__':
    unittest.main(verbosity=2)
