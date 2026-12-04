#!/usr/bin/env python
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit
import re
import unittest
import sqlalchemy as sa
from sqlalchemy import event as sa_event
from app import create_app, db
from app.models import User, Event, Rsvp, RSVP_GOING, RSVP_NOT_GOING
from config import Config


class RsvpWebTestConfig(Config):
    TESTING = True
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


class RsvpCsrfTestConfig(RsvpWebTestConfig):
    WTF_CSRF_ENABLED = True


PAST_FLASH = 'You cannot RSVP to a past event.'


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class RsvpWebBase(unittest.TestCase):
    """Requests run in their own app contexts: Flask-Login keeps the current
    user on ``g``, so a context pushed for the whole test would leak one
    client's identity into the next request."""

    config_class = RsvpWebTestConfig

    def setUp(self):
        self.app = create_app(self.config_class)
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

    @staticmethod
    def token_from(html):
        tag = re.search(r'<input[^>]*name="csrf_token"[^>]*>', html)
        if tag is None:
            return ''
        return re.search(r'value="([^"]*)"', tag.group(0)).group(1)

    def login(self, username):
        client = self.app.test_client()
        token = self.token_from(
            client.get('/auth/login').get_data(as_text=True))
        response = client.post('/auth/login', data={
            'username': username, 'password': 'cat', 'csrf_token': token})
        self.assertEqual(response.status_code, 302)
        return client

    def token(self, client=None):
        client = client or self.client
        return self.token_from(client.get('/events').get_data(as_text=True))

    @staticmethod
    def future(**delta):
        return utcnow().replace(second=0, microsecond=0) + timedelta(**delta)

    def add_user(self, username):
        with self.app.app_context():
            u = User(username=username, email=username + '@example.com')
            db.session.add(u)
            db.session.commit()
            return u.id

    def add_event(self, title, starts_at=None, author='susan', **kwargs):
        with self.app.app_context():
            user = db.session.scalar(
                sa.select(User).where(User.username == author))
            e = Event(title=title, starts_at=starts_at or self.future(days=2),
                      location=kwargs.pop('location', 'Town Hall'),
                      author=user, **kwargs)
            db.session.add(e)
            db.session.commit()
            return e.id

    def add_rsvp(self, event_id, username, status=RSVP_GOING):
        with self.app.app_context():
            user = db.session.scalar(
                sa.select(User).where(User.username == username))
            db.session.add(Rsvp(event_id=event_id, user_id=user.id,
                                status=status))
            db.session.commit()

    def answers(self, event_id):
        with self.app.app_context():
            query = sa.select(User.username, Rsvp.status).join(
                Rsvp, Rsvp.user_id == User.id).where(
                Rsvp.event_id == event_id)
            return dict(db.session.execute(query).tuples().all())

    def post_rsvp(self, event_id, status, client=None, **extra):
        client = client or self.client
        data = {'status': status, 'csrf_token': self.token(client)}
        data.update(extra)
        return client.post('/events/{}/rsvp'.format(event_id), data=data)

    def get(self, path, client=None):
        response = (client or self.client).get(path)
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def button(self, html, test_id):
        tag = re.search(
            r'<button[^>]*data-testid="{}"[^>]*>'.format(re.escape(test_id)),
            html)
        return tag.group(0) if tag else None


class RsvpWebCase(RsvpWebBase):
    def test_anonymous_requests_are_sent_to_login(self):
        event_id = self.add_event('Meetup')
        client = self.app.test_client()
        for response in [client.get('/events/{}'.format(event_id)),
                         client.post('/events/{}/rsvp'.format(event_id),
                                     data={'status': 'going'}),
                         client.get('/my_rsvps')]:
            self.assertEqual(response.status_code, 302)
            self.assertEqual(urlsplit(response.headers['Location']).path,
                             '/auth/login')
        self.assertEqual(self.answers(event_id), {})

    def test_my_rsvps_link_is_signed_in_only(self):
        anonymous = self.app.test_client().get('/auth/login')
        self.assertNotIn('My RSVPs', anonymous.get_data(as_text=True))
        self.assertIn('href="/my_rsvps">My RSVPs</a>', self.get('/events'))

    def test_my_rsvps_link_is_current_only_on_its_page(self):
        marked = 'aria-current="page" href="/my_rsvps"'
        self.assertIn(marked, self.get('/my_rsvps'))
        self.assertNotIn(marked, self.get('/events'))
        self.assertNotIn(marked, self.get('/'))

    def test_events_page_offers_rsvp_controls_and_a_count(self):
        event_id = self.add_event('Meetup')
        self.add_rsvp(event_id, 'susan')
        html = self.get('/events')
        self.assertIn('data-testid="going-count-{}">1 going<'.format(event_id),
                      html)
        for name in ['going', 'not-going']:
            button = self.button(html, 'rsvp-{}-{}'.format(name, event_id))
            self.assertIn('aria-pressed="false"', button)
        self.assertIsNone(self.button(html, 'rsvp-remove-{}'.format(event_id)))
        self.assertIn('href="/events/{}"'.format(event_id), html)
        self.assertIn('data-testid="event-details-{}"'.format(event_id), html)

    def test_events_page_marks_the_current_answer(self):
        going_id = self.add_event('Going meetup')
        not_going_id = self.add_event('Declined meetup')
        self.add_rsvp(going_id, 'john', RSVP_GOING)
        self.add_rsvp(not_going_id, 'john', RSVP_NOT_GOING)
        html = self.get('/events')
        self.assertIn('aria-pressed="true"',
                      self.button(html, 'rsvp-going-{}'.format(going_id)))
        self.assertIn('aria-pressed="false"',
                      self.button(html, 'rsvp-not-going-{}'.format(going_id)))
        self.assertIn('aria-pressed="false"',
                      self.button(html, 'rsvp-going-{}'.format(not_going_id)))
        self.assertIn(
            'aria-pressed="true"',
            self.button(html, 'rsvp-not-going-{}'.format(not_going_id)))
        for event_id in [going_id, not_going_id]:
            self.assertIsNotNone(
                self.button(html, 'rsvp-remove-{}'.format(event_id)))

    def test_events_page_controls_are_keyed_to_the_event_not_the_row(self):
        first = self.add_event('First meetup', self.future(days=1))
        second = self.add_event('Second meetup', self.future(days=2))
        self.add_rsvp(second, 'john')
        html = self.get('/events')
        self.assertIsNone(self.button(html, 'rsvp-remove-{}'.format(first)))
        self.assertIsNotNone(self.button(html, 'rsvp-remove-{}'.format(second)))

    def test_events_page_counts_with_a_fixed_number_of_rsvp_queries(self):
        for n in range(5):
            event_id = self.add_event('Meetup {}'.format(n),
                                      self.future(days=n + 1))
            self.add_rsvp(event_id, 'susan')
        statements = []

        def record(conn, cursor, statement, *args):
            statements.append(statement)

        with self.app.app_context():
            engine = db.engine
        sa_event.listen(engine, 'before_cursor_execute', record)
        try:
            self.get('/events')
        finally:
            sa_event.remove(engine, 'before_cursor_execute', record)
        self.assertLessEqual(
            len([s for s in statements if 'FROM rsvp' in s]), 2)

    def test_events_page_keeps_its_page_in_next(self):
        for n in range(26):
            self.add_event('Meetup {:02d}'.format(n),
                           self.future(days=n + 1))
        self.assertIn('name="next" value="/events"', self.get('/events'))
        self.assertIn('name="next" value="/events?page=2"',
                      self.get('/events?page=2'))

    def test_going_then_not_going_then_remove(self):
        event_id = self.add_event('Meetup')
        self.add_rsvp(event_id, 'susan')
        steps = [
            ('going', 'You are going to this event.',
             {'susan': RSVP_GOING, 'john': RSVP_GOING}, '2 going'),
            ('not_going', 'You are not going to this event.',
             {'susan': RSVP_GOING, 'john': RSVP_NOT_GOING}, '1 going'),
            ('remove', 'Your RSVP has been removed.',
             {'susan': RSVP_GOING}, '1 going'),
        ]
        for status, message, expected, count in steps:
            response = self.post_rsvp(event_id, status, next='/events')
            self.assertEqual(response.status_code, 302)
            self.assertEqual(urlsplit(response.headers['Location']).path,
                             '/events')
            html = self.client.get('/events').get_data(as_text=True)
            self.assertEqual(self.answers(event_id), expected)
            self.assertIn(
                'data-testid="going-count-{}">{}<'.format(event_id, count),
                html)
            # The flash is consumed by the page the redirect lands on.
            self.assertIn(message, html)

    def test_flash_follows_the_redirect(self):
        event_id = self.add_event('Meetup')
        response = self.post_rsvp(event_id, 'going', next='/events')
        self.assertEqual(response.status_code, 302)
        html = self.get('/events')
        self.assertIn('You are going to this event.', html)

    def test_remove_without_an_answer_changes_nothing(self):
        event_id = self.add_event('Meetup')
        self.add_rsvp(event_id, 'susan')
        response = self.post_rsvp(event_id, 'remove')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.answers(event_id), {'susan': RSVP_GOING})

    def test_without_next_the_member_returns_to_the_event_page(self):
        event_id = self.add_event('Meetup')
        response = self.post_rsvp(event_id, 'going')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(urlsplit(response.headers['Location']).path,
                         '/events/{}'.format(event_id))

    def test_a_local_next_is_honoured(self):
        event_id = self.add_event('Meetup')
        response = self.post_rsvp(event_id, 'going', next='/events?page=2')
        location = urlsplit(response.headers['Location'])
        self.assertEqual((location.path, location.query),
                         ('/events', 'page=2'))

    def test_an_off_site_next_is_ignored(self):
        event_id = self.add_event('Meetup')
        for target in ['https://evil.example/', '//evil.example/',
                       '/\\evil.example', 'http:evil.example',
                       'javascript:alert(1)', 'evil.example', '/ok\r\nX: y']:
            response = self.post_rsvp(event_id, 'going', next=target)
            self.assertEqual(response.status_code, 302, target)
            location = urlsplit(response.headers['Location'])
            self.assertEqual(location.netloc, '', target)
            self.assertEqual(location.path, '/events/{}'.format(event_id),
                             target)

    def test_an_invalid_status_changes_nothing(self):
        event_id = self.add_event('Meetup')
        self.add_rsvp(event_id, 'john', RSVP_NOT_GOING)
        for status in ['maybe', '', 'GOING']:
            response = self.post_rsvp(event_id, status)
            self.assertEqual(response.status_code, 302)
        response = self.client.post(
            '/events/{}/rsvp'.format(event_id),
            data={'csrf_token': self.token()})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.answers(event_id), {'john': RSVP_NOT_GOING})

    def test_a_past_event_rejects_every_change(self):
        past_id = self.add_event('Old meetup', self.future(hours=-3))
        answered_id = self.add_event('Old gathering', self.future(hours=-2))
        self.add_rsvp(answered_id, 'john', RSVP_GOING)
        for status in ['going', 'not_going', 'remove']:
            response = self.post_rsvp(past_id, status, next='/events')
            self.assertEqual(response.status_code, 302)
            self.assertIn(PAST_FLASH, self.get('/events'))
            response = self.post_rsvp(answered_id, status, next='/events')
            self.assertEqual(response.status_code, 302)
            self.assertIn(PAST_FLASH, self.get('/events'))
        self.assertEqual(self.answers(past_id), {})
        self.assertEqual(self.answers(answered_id), {'john': RSVP_GOING})

    def test_unknown_event_is_404(self):
        self.assertEqual(self.client.get('/events/999').status_code, 404)
        self.assertEqual(self.post_rsvp(999, 'going').status_code, 404)

    def test_detail_page_shows_the_event_and_who_is_going(self):
        starts_at = self.future(days=3).replace(hour=18, minute=30)
        event_id = self.add_event(
            'Garden party', starts_at, location='Rose Garden',
            description='Bring a friend\nand a chair')
        self.add_user('amy')
        self.add_rsvp(event_id, 'susan')
        self.add_rsvp(event_id, 'amy')
        self.add_rsvp(event_id, 'john', RSVP_NOT_GOING)
        html = self.get('/events/{}'.format(event_id))
        self.assertIn('Garden party', html)
        self.assertIn(starts_at.strftime('%Y-%m-%d 18:30 UTC'), html)
        self.assertIn('Rose Garden', html)
        self.assertIn('Bring a friend\nand a chair', html)
        self.assertIn('href="/user/susan">susan</a>', html)
        self.assertIn('data-testid="going-count-{}">2 going<'.format(event_id),
                      html)
        self.assertLess(html.index('>amy</a>'), html.rindex('>susan</a>'))
        self.assertNotIn('>john</a>', html)
        self.assertIsNotNone(
            self.button(html, 'rsvp-going-{}'.format(event_id)))
        self.assertIn('aria-pressed="true"',
                      self.button(html, 'rsvp-not-going-{}'.format(event_id)))

    def test_detail_page_without_attendees_says_so(self):
        event_id = self.add_event('Meetup')
        html = self.get('/events/{}'.format(event_id))
        self.assertIn('0 going', html)
        self.assertIn('Nobody is going yet.', html)

    def test_detail_page_is_the_same_for_the_author(self):
        event_id = self.add_event('Meetup', author='john')
        self.add_rsvp(event_id, 'susan')
        html = self.get('/events/{}'.format(event_id))
        self.assertIn('Meetup', html)
        self.assertIn('href="/user/susan">susan</a>', html)
        self.assertIn('1 going', html)
        self.assertIsNotNone(
            self.button(html, 'rsvp-going-{}'.format(event_id)))

    def test_detail_page_of_a_past_event_is_read_only(self):
        event_id = self.add_event('Old meetup', self.future(hours=-3))
        self.add_rsvp(event_id, 'susan')
        html = self.get('/events/{}'.format(event_id))
        self.assertIn('Old meetup', html)
        self.assertIn('1 going', html)
        self.assertIn('href="/user/susan">susan</a>', html)
        self.assertNotIn('data-testid="rsvp-', html)
        self.assertNotIn('/events/{}/rsvp'.format(event_id), html)

    def test_detail_page_escapes_html(self):
        event_id = self.add_event('<script>alert(1)</script>',
                                  description='<b>bold</b>')
        self.add_user('evil<i>')
        self.add_rsvp(event_id, 'evil<i>')
        html = self.get('/events/{}'.format(event_id))
        self.assertNotIn('<script>alert(1)</script>', html)
        self.assertNotIn('<b>bold</b>', html)
        self.assertNotIn('evil<i>', html)
        self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;', html)
        self.assertIn('evil&lt;i&gt;', html)

    def test_detail_page_pages_its_attendees(self):
        event_id = self.add_event('Big meetup')
        for n in range(26):
            self.add_user('guest{:02d}'.format(n))
            self.add_rsvp(event_id, 'guest{:02d}'.format(n))
        path = '/events/{}'.format(event_id)
        first = self.get(path)
        self.assertIn('26 going', first)
        self.assertEqual(first.count('data-testid="attendee-'), 25)
        self.assertIn('>guest00</a>', first)
        self.assertNotIn('>guest25</a>', first)
        self.assertIn('href="{}?page=2"'.format(path), first)
        self.assertIn('Newer attendees', first)
        self.assertIn('Older attendees', first)
        second = self.get(path + '?page=2')
        self.assertEqual(second.count('data-testid="attendee-'), 1)
        self.assertIn('>guest25</a>', second)
        self.assertIn('href="{}?page=1"'.format(path), second)
        beyond = self.get(path + '?page=9')
        self.assertEqual(beyond.count('data-testid="attendee-'), 0)

    def test_detail_page_has_no_navigation_for_one_page(self):
        event_id = self.add_event('Meetup')
        self.add_rsvp(event_id, 'susan')
        self.assertNotIn('Attendee navigation',
                         self.get('/events/{}'.format(event_id)))

    def test_my_rsvps_lists_upcoming_events_going_soonest_first(self):
        later = self.add_event('Later gathering', self.future(days=5))
        sooner = self.add_event('Sooner gathering', self.future(days=1))
        declined = self.add_event('Declined gathering', self.future(days=2))
        self.add_event('Unanswered gathering', self.future(days=3))
        finished = self.add_event('Finished gathering', self.future(hours=-5))
        others = self.add_event('Susans gathering', self.future(days=4))
        self.add_rsvp(later, 'john')
        self.add_rsvp(sooner, 'john')
        self.add_rsvp(declined, 'john', RSVP_NOT_GOING)
        self.add_rsvp(finished, 'john')
        self.add_rsvp(others, 'susan')
        html = self.get('/my_rsvps')
        self.assertLess(html.index('Sooner gathering'),
                        html.index('Later gathering'))
        for title in ['Declined gathering', 'Unanswered gathering',
                      'Finished gathering', 'Susans gathering']:
            self.assertNotIn(title, html)
        self.assertEqual(html.count('data-testid="my-rsvp-details-'), 2)
        self.assertIn('href="/events/{}"'.format(sooner), html)
        self.assertNotIn('You are not going to any upcoming events yet.', html)

    def test_my_rsvps_empty_state_links_to_events(self):
        html = self.get('/my_rsvps')
        self.assertIn('You are not going to any upcoming events yet.', html)
        self.assertIn('href="/events"', html)

    def test_my_rsvps_pages_at_25(self):
        for n in range(26):
            event_id = self.add_event('Gathering {:02d}'.format(n),
                                      self.future(days=n + 1))
            self.add_rsvp(event_id, 'john')
        first = self.get('/my_rsvps')
        self.assertEqual(first.count('data-testid="my-rsvp-details-'), 25)
        self.assertIn('Gathering 00', first)
        self.assertNotIn('Gathering 25', first)
        self.assertIn('href="/my_rsvps?page=2"', first)
        second = self.get('/my_rsvps?page=2')
        self.assertEqual(second.count('data-testid="my-rsvp-details-'), 1)
        self.assertIn('Gathering 25', second)

    def test_deleting_an_event_with_rsvps_still_works(self):
        event_id = self.add_event('Meetup', author='john')
        self.add_rsvp(event_id, 'susan')
        self.add_rsvp(event_id, 'john')
        response = self.client.post('/events/{}/delete'.format(event_id),
                                    follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('Your event has been deleted.',
                      response.get_data(as_text=True))
        self.assertEqual(self.client.get(
            '/events/{}'.format(event_id)).status_code, 404)
        with self.app.app_context():
            self.assertEqual(
                db.session.scalar(sa.select(sa.func.count(Rsvp.id))), 0)

    def test_another_members_answer_is_untouched(self):
        event_id = self.add_event('Meetup')
        self.add_rsvp(event_id, 'susan', RSVP_NOT_GOING)
        self.post_rsvp(event_id, 'going')
        self.assertEqual(self.answers(event_id),
                         {'susan': RSVP_NOT_GOING, 'john': RSVP_GOING})


class RsvpCsrfCase(RsvpWebBase):
    config_class = RsvpCsrfTestConfig

    def test_a_post_without_a_token_changes_nothing(self):
        event_id = self.add_event('Meetup')
        self.add_rsvp(event_id, 'john', RSVP_NOT_GOING)
        for status in ['going', 'remove']:
            response = self.client.post('/events/{}/rsvp'.format(event_id),
                                        data={'status': status})
            self.assertEqual(response.status_code, 302)
        response = self.client.post('/events/{}/rsvp'.format(event_id),
                                    data={'status': 'going',
                                          'csrf_token': 'forged'})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.answers(event_id), {'john': RSVP_NOT_GOING})

    def test_a_post_with_the_page_token_is_accepted(self):
        event_id = self.add_event('Meetup')
        self.assertNotEqual(self.token(), '')
        response = self.post_rsvp(event_id, 'going')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.answers(event_id), {'john': RSVP_GOING})

    def test_the_controls_carry_a_token(self):
        event_id = self.add_event('Meetup')
        html = self.get('/events/{}'.format(event_id))
        self.assertIn('name="csrf_token"', html)


if __name__ == '__main__':
    unittest.main(verbosity=2)
