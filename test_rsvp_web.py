#!/usr/bin/env python
from datetime import datetime, timedelta, timezone
import re
from urllib.parse import urlsplit, parse_qs
import unittest
from unittest import mock
import sqlalchemy as sa
from app import create_app, db
from app.models import User, Event, Rsvp, going_counts, RSVP_GOING, \
    RSVP_NOT_GOING
from config import Config


class RsvpWebTestConfig(Config):
    TESTING = True
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


class RsvpWebCsrfTestConfig(RsvpWebTestConfig):
    WTF_CSRF_ENABLED = True


class RsvpWebCase(unittest.TestCase):
    """Requests run in their own app contexts: Flask-Login keeps the current
    user on ``g``, so a context pushed for the whole test would leak one
    client's identity into the next request."""

    config_class = RsvpWebTestConfig

    def setUp(self):
        self.app = create_app(self.config_class)
        with self.app.app_context():
            db.create_all()
            for username in ['host', 'john', 'susan']:
                self.add_user(username, password='cat')
        self.client = self.login('john')

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    @staticmethod
    def add_user(username, password=None):
        u = User(username=username, email=username + '@example.com')
        if password:
            u.set_password(password)
        db.session.add(u)
        db.session.commit()
        return u

    @staticmethod
    def csrf_token(client, path):
        body = client.get(path).get_data(as_text=True)
        return re.search(r'name="csrf_token"[^>]*value="([^"]+)"',
                         body).group(1)

    def login(self, username):
        client = self.app.test_client()
        data = {'username': username, 'password': 'cat'}
        if self.app.config['WTF_CSRF_ENABLED']:
            data['csrf_token'] = self.csrf_token(client, '/auth/login')
        response = client.post('/auth/login', data=data)
        self.assertEqual(response.status_code, 302)
        return client

    @staticmethod
    def utcnow():
        return datetime.now(timezone.utc).replace(tzinfo=None)

    def add_event(self, title='Meetup', author='host', **delta):
        with self.app.app_context():
            user = db.session.scalar(
                sa.select(User).where(User.username == author))
            e = Event(title=title, starts_at=self.utcnow() + timedelta(
                          **(delta or {'days': 3})),
                      location='Town Hall', author=user)
            db.session.add(e)
            db.session.commit()
            return e.id

    def add_rsvp(self, event_id, username, status=RSVP_GOING):
        # Writes the row directly, so it also works for a past event.
        with self.app.app_context():
            user = db.session.scalar(
                sa.select(User).where(User.username == username))
            db.session.add(Rsvp(event_id=event_id, user_id=user.id,
                                status=status))
            db.session.commit()

    def rsvps(self, event_id):
        with self.app.app_context():
            query = sa.select(User.username, Rsvp.status).join(
                Rsvp, Rsvp.user_id == User.id).where(
                Rsvp.event_id == event_id).order_by(User.username)
            return [tuple(row) for row in db.session.execute(query)]

    def rsvp(self, event_id, status, client=None, **extra):
        data = {'status': status}
        data.update(extra)
        return (client or self.client).post(
            '/events/{}/rsvp'.format(event_id), data=data)

    def body(self, path, client=None):
        response = (client or self.client).get(path)
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def count_text(self, body, event_id):
        match = re.search(
            r'data-testid="going-count-{}"[^>]*>\s*(.*?)\s*<'.format(event_id),
            body)
        self.assertIsNotNone(match, 'no going count for ' + str(event_id))
        return match.group(1)


class RsvpAccessTests(RsvpWebCase):
    def test_anonymous_requests_redirect_to_login(self):
        event_id = self.add_event()
        client = self.app.test_client()
        for method, path in [('get', '/events/{}'.format(event_id)),
                             ('post', '/events/{}/rsvp'.format(event_id)),
                             ('get', '/my_rsvps')]:
            with self.subTest(path):
                response = getattr(client, method)(path)
                self.assertEqual(response.status_code, 302)
                location = urlsplit(response.headers['Location'])
                self.assertEqual(location.path, '/auth/login')
                self.assertEqual(parse_qs(location.query)['next'], [path])
        self.assertEqual(self.rsvps(event_id), [])

    def test_nav_link_is_signed_in_only(self):
        anonymous = self.app.test_client().get('/auth/login')
        self.assertNotIn('My RSVPs', anonymous.get_data(as_text=True))
        body = self.body('/index')
        self.assertIn('href="/my_rsvps"', body)
        self.assertNotIn(
            'aria-current="page" href="/my_rsvps"', body)

    def test_nav_link_is_current_on_my_rsvps(self):
        body = self.body('/my_rsvps')
        self.assertIn('aria-current="page" href="/my_rsvps"', body)
        self.assertNotIn('aria-current="page" href="/events"', body)

    def test_unknown_event_is_404(self):
        self.assertEqual(self.client.get('/events/999').status_code, 404)
        self.assertEqual(self.rsvp(999, 'going').status_code, 404)


class RsvpActionTests(RsvpWebCase):
    def test_going_not_going_change_and_remove(self):
        event_id = self.add_event()
        steps = [
            ('going', 'You are going to this event.', [('john', 'going')]),
            ('not_going', 'You are not going to this event.',
             [('john', 'not_going')]),
            ('going', 'You are going to this event.', [('john', 'going')]),
            ('remove', 'Your RSVP has been removed.', []),
        ]
        for status, message, expected in steps:
            with self.subTest(status=status):
                response = self.rsvp(event_id, status)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(self.rsvps(event_id), expected)
                body = self.body('/events')
                self.assertIn(message, body)

    def test_removing_without_an_answer_is_harmless(self):
        event_id = self.add_event()
        response = self.rsvp(event_id, 'remove')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.rsvps(event_id), [])

    def test_rsvp_creates_one_row_per_user_and_event(self):
        event_id = self.add_event()
        susan = self.login('susan')
        for client in (self.client, susan, self.client, susan):
            self.rsvp(event_id, 'going', client=client)
        self.assertEqual(self.rsvps(event_id),
                         [('john', 'going'), ('susan', 'going')])

    def test_default_redirect_is_the_detail_page(self):
        event_id = self.add_event()
        response = self.rsvp(event_id, 'going')
        self.assertEqual(urlsplit(response.headers['Location']).path,
                         '/events/{}'.format(event_id))

    def test_local_next_is_honoured(self):
        event_id = self.add_event()
        response = self.rsvp(event_id, 'going', next='/events?page=2')
        location = urlsplit(response.headers['Location'])
        self.assertEqual((location.path, location.query),
                         ('/events', 'page=2'))
        self.assertEqual(location.netloc, '')

    def test_off_site_next_is_ignored(self):
        event_id = self.add_event()
        for target in ['https://evil.example/x', '//evil.example/x',
                       '/\\evil.example', '\\\\evil.example',
                       'javascript:alert(1)', 'events', ' //evil.example']:
            with self.subTest(target):
                response = self.rsvp(event_id, 'going', next=target)
                self.assertEqual(response.status_code, 302)
                location = urlsplit(response.headers['Location'])
                self.assertEqual(location.netloc, '')
                self.assertEqual(location.path,
                                 '/events/{}'.format(event_id))

    def test_invalid_status_changes_nothing(self):
        event_id = self.add_event()
        self.add_rsvp(event_id, 'john', RSVP_NOT_GOING)
        for status in ['maybe', '', 'GOING', 'Remove']:
            with self.subTest(status):
                response = self.rsvp(event_id, status)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(self.rsvps(event_id),
                                 [('john', 'not_going')])
        response = self.client.post('/events/{}/rsvp'.format(event_id))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.rsvps(event_id), [('john', 'not_going')])

    def test_past_event_rejects_every_action(self):
        event_id = self.add_event('Old meetup', hours=-2)
        self.add_rsvp(event_id, 'john', RSVP_GOING)
        for status in ['going', 'not_going', 'remove']:
            with self.subTest(status):
                response = self.rsvp(event_id, status)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(self.rsvps(event_id), [('john', 'going')])
                body = self.body(response.headers['Location'])
                self.assertIn('You cannot RSVP to a past event.', body)

    def test_past_event_without_an_answer_stays_empty(self):
        event_id = self.add_event('Old meetup', hours=-2)
        self.rsvp(event_id, 'going')
        self.assertEqual(self.rsvps(event_id), [])

    def test_author_can_rsvp_to_own_event(self):
        event_id = self.add_event(author='john')
        self.rsvp(event_id, 'going')
        self.assertEqual(self.rsvps(event_id), [('john', 'going')])

    def test_deleting_an_event_with_rsvps_still_works(self):
        event_id = self.add_event(author='john')
        self.add_rsvp(event_id, 'susan', RSVP_GOING)
        self.add_rsvp(event_id, 'john', RSVP_NOT_GOING)
        response = self.client.post('/events/{}/delete'.format(event_id))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(urlsplit(response.headers['Location']).path,
                         '/events')
        self.assertIn('Your event has been deleted.', self.body('/events'))
        self.assertEqual(self.rsvps(event_id), [])
        with self.app.app_context():
            self.assertEqual(db.session.scalar(
                sa.select(sa.func.count()).select_from(Event)), 0)


class RsvpCsrfTests(RsvpWebCase):
    config_class = RsvpWebCsrfTestConfig

    def test_post_without_token_changes_nothing(self):
        event_id = self.add_event()
        response = self.rsvp(event_id, 'going')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.rsvps(event_id), [])
        self.assertNotIn('You are going to this event.', self.body('/events'))

    def test_post_with_wrong_token_changes_nothing(self):
        event_id = self.add_event()
        response = self.rsvp(event_id, 'going', csrf_token='forged')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.rsvps(event_id), [])

    def test_post_with_page_token_works(self):
        event_id = self.add_event()
        token = self.csrf_token(self.client, '/events')
        response = self.rsvp(event_id, 'going', csrf_token=token)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.rsvps(event_id), [('john', 'going')])

    def test_every_control_carries_a_token(self):
        event_id = self.add_event()
        for path in ['/events', '/events/{}'.format(event_id)]:
            with self.subTest(path):
                form = re.search(
                    r'<form action="/events/{}/rsvp".*?</form>'.format(
                        event_id), self.body(path), re.S)
                self.assertIn('name="csrf_token"', form.group(0))


class EventsPageControlTests(RsvpWebCase):
    def button(self, body, name, event_id):
        match = re.search(
            r'<button\b[^>]*data-testid="{}-{}"[^>]*>(.*?)</button>'.format(
                name, event_id), body, re.S)
        return match.group(0) if match else None

    def test_controls_and_count_per_event(self):
        first = self.add_event('First', days=1)
        second = self.add_event('Second', days=2)
        self.add_rsvp(first, 'susan', RSVP_GOING)
        self.add_rsvp(first, 'host', RSVP_GOING)
        self.add_rsvp(first, 'john', RSVP_NOT_GOING)
        body = self.body('/events')
        self.assertEqual(self.count_text(body, first), '2 going')
        self.assertEqual(self.count_text(body, second), '0 going')
        for event_id in (first, second):
            self.assertIn('data-testid="event-{}"'.format(event_id), body)
            self.assertIn('id="event-title-{}"'.format(event_id), body)
            self.assertIn('href="/events/{}"'.format(event_id), body)
            self.assertIsNotNone(self.button(body, 'rsvp-going', event_id))
            self.assertIsNotNone(self.button(body, 'rsvp-not-going', event_id))
        self.assertIn('Details', body)
        self.assertIsNotNone(self.button(body, 'rsvp-remove', first))
        self.assertIsNone(self.button(body, 'rsvp-remove', second))

    def test_current_answer_is_the_pressed_button(self):
        event_id = self.add_event()
        unanswered = self.body('/events')
        for name in ['rsvp-going', 'rsvp-not-going']:
            self.assertIn('aria-pressed="false"',
                          self.button(unanswered, name, event_id))
        for status, pressed, other in [
                ('going', 'rsvp-going', 'rsvp-not-going'),
                ('not_going', 'rsvp-not-going', 'rsvp-going')]:
            with self.subTest(status):
                self.rsvp(event_id, status)
                body = self.body('/events')
                self.assertIn('aria-pressed="true"',
                              self.button(body, pressed, event_id))
                self.assertIn('aria-pressed="false"',
                              self.button(body, other, event_id))
                self.assertRegex(self.button(body, pressed, event_id),
                                 r'class="[^"]*\bbtn-(success|secondary)\b')

    def test_each_button_posts_its_status(self):
        event_id = self.add_event()
        self.rsvp(event_id, 'going')
        body = self.body('/events')
        for name, status in [('rsvp-going', 'going'),
                             ('rsvp-not-going', 'not_going'),
                             ('rsvp-remove', 'remove')]:
            self.assertIn('value="{}"'.format(status),
                          self.button(body, name, event_id))
        self.assertIn('action="/events/{}/rsvp"'.format(event_id), body)

    def test_controls_send_the_visitor_back_to_the_same_page(self):
        self.add_event()
        self.assertIn('name="next" value="/events"', self.body('/events'))
        self.assertIn('name="next" value="/events?page=1"',
                      self.body('/events?page=1'))

    def test_one_count_query_for_the_page(self):
        ids = [self.add_event('E{}'.format(i), days=i + 1) for i in range(3)]
        for event_id in ids:
            self.add_rsvp(event_id, 'susan', RSVP_GOING)
        with mock.patch('app.main.routes.going_counts',
                        wraps=going_counts) as counts, \
                mock.patch.object(Event, 'going_count',
                                  side_effect=AssertionError('per-event')):
            body = self.body('/events')
        counts.assert_called_once_with(ids)
        for event_id in ids:
            self.assertEqual(self.count_text(body, event_id), '1 going')

    def test_empty_state_and_delete_form_are_unchanged(self):
        self.assertIn('No upcoming events yet. Create the first one above.',
                      self.body('/events'))
        event_id = self.add_event(author='john')
        body = self.body('/events')
        self.assertIn('data-testid="delete-event-{}"'.format(event_id), body)
        self.assertIn('action="/events/{}/delete"'.format(event_id), body)
        other = self.add_event('Hosted', author='host')
        self.assertNotIn('delete-event-{}'.format(other), self.body('/events'))

    def test_past_events_are_not_listed_so_have_no_controls(self):
        past = self.add_event('Old meetup', hours=-2)
        body = self.body('/events')
        self.assertNotIn('rsvp-going-{}'.format(past), body)
        self.assertNotIn('Old meetup', body)

    def test_html_in_titles_is_escaped(self):
        self.add_event('<script>alert(1)</script>')
        body = self.body('/events')
        self.assertNotIn('<script>alert(1)</script>', body)
        self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;', body)


class EventDetailTests(RsvpWebCase):
    def test_detail_shows_the_event(self):
        with self.app.app_context():
            host = db.session.scalar(
                sa.select(User).where(User.username == 'host'))
            e = Event(title='Spring Meetup',
                      starts_at=datetime(2999, 5, 17, 18, 30),
                      location='Library', description='Bring snacks',
                      author=host)
            db.session.add(e)
            db.session.commit()
            event_id = e.id
        body = self.body('/events/{}'.format(event_id))
        for text in ['Spring Meetup', '2999-05-17 18:30 UTC', 'Library',
                     'Bring snacks', 'href="/user/host"',
                     'Nobody is going yet.']:
            self.assertIn(text, body)
        self.assertIn('<title>Spring Meetup - Microblog</title>', body)
        self.assertEqual(self.count_text(body, event_id), '0 going')
        self.assertIn('data-testid="rsvp-going-{}"'.format(event_id), body)

    def test_attendees_are_listed_by_username_and_linked(self):
        event_id = self.add_event()
        for name in ['susan', 'john', 'host']:
            self.add_rsvp(event_id, name, RSVP_GOING)
        with self.app.app_context():
            self.add_user('absent')
        self.add_rsvp(event_id, 'absent', RSVP_NOT_GOING)
        body = self.body('/events/{}'.format(event_id))
        self.assertEqual(self.count_text(body, event_id), '3 going')
        self.assertNotIn('Nobody is going yet.', body)
        links = re.findall(
            r'<li class="list-group-item">\s*<a href="(/user/\w+)">(\w+)</a>',
            body)
        self.assertEqual(links, [('/user/host', 'host'),
                                 ('/user/john', 'john'),
                                 ('/user/susan', 'susan')])

    def test_detail_reflects_the_visitors_answer(self):
        event_id = self.add_event()
        self.add_rsvp(event_id, 'john', RSVP_GOING)
        body = self.body('/events/{}'.format(event_id))
        self.assertIn('aria-pressed="true"', re.search(
            r'<button\b[^>]*rsvp-going-{}[^>]*>'.format(event_id),
            body).group(0))
        self.assertIn('data-testid="rsvp-remove-{}"'.format(event_id), body)
        self.assertIn('name="next" value="/events/{}"'.format(event_id), body)

    def test_author_sees_the_same_page(self):
        event_id = self.add_event(author='john')
        body = self.body('/events/{}'.format(event_id))
        self.assertIn('href="/user/john"', body)
        self.assertIn('data-testid="rsvp-going-{}"'.format(event_id), body)

    def test_past_event_is_read_only(self):
        event_id = self.add_event('Old meetup', hours=-2)
        self.add_rsvp(event_id, 'susan', RSVP_GOING)
        body = self.body('/events/{}'.format(event_id))
        self.assertIn('Old meetup', body)
        self.assertEqual(self.count_text(body, event_id), '1 going')
        self.assertIn('href="/user/susan"', body)
        self.assertNotIn('rsvp-', body)
        self.assertNotIn('<button', body.split('</nav>', 1)[1])
        self.assertNotIn('/rsvp"', body)

    def test_past_event_with_nobody_has_an_empty_state(self):
        event_id = self.add_event('Old meetup', hours=-2)
        body = self.body('/events/{}'.format(event_id))
        self.assertIn('Nobody was going to this event.', body)

    def test_html_in_titles_and_usernames_is_escaped(self):
        event_id = self.add_event('<i>Party</i>')
        with self.app.app_context():
            self.add_user('<b>mallory</b>')
        self.add_rsvp(event_id, '<b>mallory</b>', RSVP_GOING)
        body = self.body('/events/{}'.format(event_id))
        self.assertNotIn('<i>Party</i>', body)
        self.assertNotIn('<b>mallory</b>', body)
        self.assertIn('&lt;i&gt;Party&lt;/i&gt;', body)
        self.assertIn('&lt;b&gt;mallory&lt;/b&gt;', body)

    def test_attendees_are_paged_at_25(self):
        event_id = self.add_event()
        with self.app.app_context():
            for i in range(26):
                self.add_user('guest{:02d}'.format(i))
        for i in range(26):
            self.add_rsvp(event_id, 'guest{:02d}'.format(i), RSVP_GOING)
        path = '/events/{}'.format(event_id)
        first = self.body(path)
        self.assertEqual(self.count_text(first, event_id), '26 going')
        self.assertEqual(len(re.findall(r'href="/user/guest', first)), 25)
        self.assertIn('guest24', first)
        self.assertNotIn('guest25', first)
        self.assertIn('href="{}?page=2"'.format(path), first)
        second = self.body(path + '?page=2')
        self.assertEqual(len(re.findall(r'href="/user/guest', second)), 1)
        self.assertIn('guest25', second)
        self.assertIn('href="{}?page=1"'.format(path), second)
        self.assertIn('name="next" value="{}?page=2"'.format(path), second)

    def test_out_of_range_page_is_not_an_error(self):
        event_id = self.add_event()
        self.assertEqual(
            self.client.get('/events/{}?page=9'.format(event_id)).status_code,
            200)


class MyRsvpsTests(RsvpWebCase):
    def test_empty_state_links_to_events(self):
        body = self.body('/my_rsvps')
        self.assertIn('You are not going to any upcoming events yet.', body)
        self.assertIn('<a href="/events">Browse upcoming events</a>', body)

    def test_lists_only_upcoming_going_events_soonest_first(self):
        later = self.add_event('Later', days=5)
        sooner = self.add_event('Sooner', days=1)
        declined = self.add_event('Declined', days=2)
        unanswered = self.add_event('Unanswered', days=3)
        old = self.add_event('Old', hours=-2)
        theirs = self.add_event('Susans', days=4)
        self.add_rsvp(later, 'john', RSVP_GOING)
        self.add_rsvp(sooner, 'john', RSVP_GOING)
        self.add_rsvp(declined, 'john', RSVP_NOT_GOING)
        self.add_rsvp(old, 'john', RSVP_GOING)
        self.add_rsvp(theirs, 'susan', RSVP_GOING)
        body = self.body('/my_rsvps')
        titles = re.findall(r'<h2 class="h5 mb-1"><a href="/events/\d+">'
                            r'(.*?)</a></h2>', body)
        self.assertEqual(titles, ['Sooner', 'Later'])
        self.assertIn('href="/events/{}"'.format(sooner), body)
        self.assertNotIn('You are not going to any upcoming events yet.',
                         body)
        for hidden in (declined, unanswered, old, theirs):
            self.assertNotIn('href="/events/{}"'.format(hidden), body)

    def test_shows_the_utc_start_and_location(self):
        event_id = self.add_event(days=2)
        self.add_rsvp(event_id, 'john', RSVP_GOING)
        with self.app.app_context():
            starts_at = db.session.get(Event, event_id).starts_at
        body = self.body('/my_rsvps')
        self.assertIn(starts_at.strftime('%Y-%m-%d %H:%M') + ' UTC', body)
        self.assertIn('Town Hall', body)

    def test_rsvping_adds_to_the_list_and_removing_drops_it(self):
        event_id = self.add_event('Meetup')
        self.rsvp(event_id, 'going')
        self.assertIn('Meetup', self.body('/my_rsvps'))
        self.rsvp(event_id, 'remove')
        self.assertNotIn('Meetup', self.body('/my_rsvps'))

    def test_paged_at_25(self):
        ids = [self.add_event('Meetup-{:02d}'.format(i), hours=i + 1)
               for i in range(26)]
        for event_id in ids:
            self.add_rsvp(event_id, 'john', RSVP_GOING)
        first = self.body('/my_rsvps')
        self.assertEqual(len(re.findall(r'href="/events/\d+"', first)), 25)
        self.assertIn('Meetup-00', first)
        self.assertNotIn('Meetup-25', first)
        self.assertIn('href="/my_rsvps?page=2"', first)
        second = self.body('/my_rsvps?page=2')
        self.assertEqual(len(re.findall(r'href="/events/\d+"', second)), 1)
        self.assertIn('Meetup-25', second)
        self.assertIn('href="/my_rsvps?page=1"', second)


if __name__ == '__main__':
    unittest.main(verbosity=2)
