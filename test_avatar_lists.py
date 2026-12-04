#!/usr/bin/env python
from base64 import b64encode
from datetime import datetime, timedelta, timezone
from hashlib import md5
from html import unescape
from io import BytesIO
import re
import unittest
from PIL import Image
from app import create_app, db
from app.models import User, Event, Rsvp, RSVP_GOING
from config import Config

IMG_TAG = re.compile(r'<img\b[^>]*>')
ITEM = re.compile(r'<li class="list-group-item"[^>]*>(.*?)</li>', re.S)
EVENT_ITEM = re.compile(
    r'<li class="list-group-item" data-testid="event-(\d+)">(.*?)</li>', re.S)


class AvatarListsTestConfig(Config):
    TESTING = True
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


def png():
    out = BytesIO()
    Image.new('RGB', (8, 8), (255, 0, 0)).save(out, 'PNG')
    return out.getvalue()


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def gravatar(username, size=32):
    digest = md5((username + '@example.com').encode()).hexdigest()
    return f'https://www.gravatar.com/avatar/{digest}?d=identicon&s={size}'


def images(html):
    """The <img> tags of a fragment as attribute dicts, values unescaped."""
    return [dict((name, unescape(value)) for name, value in
                 re.findall(r'([\w-]+)="([^"]*)"', tag))
            for tag in IMG_TAG.findall(html)]


def small_avatars(html):
    return [tag for tag in images(html) if tag.get('width') == '32']


def items(body):
    return ITEM.findall(body)


class AvatarListsCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(AvatarListsTestConfig)
        if 'main.avatar_image' not in self.app.view_functions:
            # The real endpoint is built elsewhere; the avatar URL only needs
            # something url_for can resolve.
            self.app.add_url_rule('/avatar/<int:id>',
                                  endpoint='main.avatar_image',
                                  view_func=lambda id: '')
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.host = self.add_user('host', upload=True)
        self.alice = self.add_user('alice', upload=True)
        self.bob = self.add_user('bob')
        self.john = self.add_user('john')
        self.client = self.login('john')

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def add_user(self, username, upload=False):
        u = User(username=username, email=username + '@example.com')
        u.set_password('test-password')
        if upload:
            u.set_avatar(png())
        db.session.add(u)
        db.session.commit()
        return u

    def login(self, username):
        client = self.app.test_client()
        response = client.post('/auth/login', data={
            'username': username, 'password': 'test-password'})
        self.assertEqual(response.status_code, 302)
        return client

    def add_event(self, title='Meetup', author=None, **delta):
        e = Event(title=title, starts_at=utcnow() + timedelta(
                      **(delta or {'days': 3})),
                  location='Town Hall', author=author or self.host)
        db.session.add(e)
        db.session.commit()
        return e

    def add_rsvp(self, event, user):
        db.session.add(Rsvp(event=event, user=user, status=RSVP_GOING))
        db.session.commit()

    def body(self, path):
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def uploaded_url(self, user, size=32):
        with self.app.test_request_context():
            url = user.avatar(size)
        self.assertIn(f'/avatar/{user.id}', url)
        return url

    def assert_small_avatar(self, tag, src):
        self.assertEqual(tag['src'], src)
        self.assertEqual(tag['width'], '32')
        self.assertEqual(tag['height'], '32')
        self.assertEqual(tag['alt'], '')


class EventsPageTests(AvatarListsCase):
    def test_each_event_shows_its_authors_avatar(self):
        mine = self.add_event('From host', hours=2)
        theirs = self.add_event('From bob', author=self.bob, hours=4)
        rows = {int(event_id): images(item) for event_id, item in
                EVENT_ITEM.findall(self.body('/events'))}
        self.assertEqual(set(rows), {mine.id, theirs.id})
        self.assertEqual(len(rows[mine.id]), 1)
        self.assertEqual(len(rows[theirs.id]), 1)
        self.assert_small_avatar(rows[mine.id][0],
                                 self.uploaded_url(self.host))
        self.assert_small_avatar(rows[theirs.id][0], gravatar('bob'))

    def test_uploaded_picture_replaces_gravatar_only_for_the_uploader(self):
        self.add_event('From host', hours=2)
        self.add_event('From bob', author=self.bob, hours=4)
        srcs = [tag['src'] for tag in small_avatars(self.body('/events'))]
        self.assertEqual(srcs, [self.uploaded_url(self.host),
                                gravatar('bob')])
        self.assertNotIn(gravatar('host'), srcs)

    def test_existing_markup_is_kept(self):
        event = self.add_event('Spring Meetup', author=self.john)
        body = self.body('/events')
        self.assertIn(f'data-testid="event-{event.id}"', body)
        self.assertIn(f'data-testid="delete-event-{event.id}"', body)
        self.assertIn(f'data-testid="going-count-{event.id}"', body)
        self.assertIn(f'data-testid="rsvp-going-{event.id}"', body)
        self.assertIn(f'<h3 class="h5 mb-1" id="event-title-{event.id}">'
                      'Spring Meetup</h3>', body)
        self.assertIn('Posted by', body)
        self.assertIn('href="/user/john"', body)

    def test_empty_state_has_no_avatar(self):
        body = self.body('/events')
        self.assertIn('No upcoming events yet.', body)
        self.assertEqual(small_avatars(body), [])

    def test_html_in_a_username_stays_escaped(self):
        evil = self.add_user('<b>evil')
        self.add_event('Odd host', author=evil)
        body = self.body('/events')
        self.assertNotIn('<b>evil', body)
        self.assertIn('&lt;b&gt;evil', body)
        self.assertEqual(len(small_avatars(body)), 1)


class EventDetailTests(AvatarListsCase):
    def attendee_rows(self, event):
        rows = []
        for item in items(self.body(f'/events/{event.id}')):
            name = re.search(r'<a href="/user/[^"]*">(.*?)</a>', item)
            self.assertIsNotNone(name)
            rows.append((unescape(name.group(1)), images(item)))
        return rows

    def test_each_attendee_shows_their_avatar(self):
        event = self.add_event()
        for user in (self.bob, self.alice):
            self.add_rsvp(event, user)
        rows = self.attendee_rows(event)
        self.assertEqual([name for name, _ in rows], ['alice', 'bob'])
        for name, tags in rows:
            self.assertEqual(len(tags), 1, name)
        self.assert_small_avatar(rows[0][1][0], self.uploaded_url(self.alice))
        self.assert_small_avatar(rows[1][1][0], gravatar('bob'))

    def test_attendee_link_still_leads_the_list_item(self):
        event = self.add_event()
        self.add_rsvp(event, self.alice)
        body = self.body(f'/events/{event.id}')
        self.assertRegex(
            body, r'<li class="list-group-item">\s*'
                  r'<a href="/user/alice">alice</a>')

    def test_clearing_the_upload_goes_back_to_gravatar(self):
        event = self.add_event()
        self.add_rsvp(event, self.alice)
        self.alice.clear_avatar()
        db.session.commit()
        rows = self.attendee_rows(event)
        self.assert_small_avatar(rows[0][1][0], gravatar('alice'))

    def test_no_attendees_means_no_avatars(self):
        event = self.add_event()
        body = self.body(f'/events/{event.id}')
        self.assertIn('Nobody is going yet.', body)
        self.assertEqual(small_avatars(body), [])

    def test_html_in_a_username_stays_escaped(self):
        evil = self.add_user('<i>evil')
        event = self.add_event()
        self.add_rsvp(event, evil)
        body = self.body(f'/events/{event.id}')
        self.assertNotIn('<i>evil', body)
        self.assertIn('&lt;i&gt;evil', body)
        self.assertEqual(len(small_avatars(body)), 1)

    def test_going_count_and_headings_are_kept(self):
        event = self.add_event()
        self.add_rsvp(event, self.alice)
        body = self.body(f'/events/{event.id}')
        self.assertIn(f'data-testid="going-count-{event.id}"', body)
        self.assertIn(f'<h1 id="event-title-{event.id}">Meetup</h1>', body)
        self.assertIn('Who is going', body)


class MyRsvpsTests(AvatarListsCase):
    def test_each_event_shows_its_authors_avatar(self):
        sooner = self.add_event('From host', hours=2)
        later = self.add_event('From bob', author=self.bob, hours=4)
        for event in (sooner, later):
            self.add_rsvp(event, self.john)
        rows = items(self.body('/my_rsvps'))
        self.assertEqual(len(rows), 2)
        self.assertIn(f'href="/events/{sooner.id}"', rows[0])
        self.assertIn(f'href="/events/{later.id}"', rows[1])
        for row, expected in zip(rows, (self.uploaded_url(self.host),
                                        gravatar('bob'))):
            tags = images(row)
            self.assertEqual(len(tags), 1)
            self.assert_small_avatar(tags[0], expected)

    def test_author_is_named_and_linked_next_to_the_avatar(self):
        event = self.add_event('From bob', author=self.bob)
        self.add_rsvp(event, self.john)
        body = self.body('/my_rsvps')
        self.assertIn('Posted by', body)
        self.assertIn('href="/user/bob"', body)

    def test_existing_markup_is_kept(self):
        event = self.add_event('Meetup')
        self.add_rsvp(event, self.john)
        body = self.body('/my_rsvps')
        self.assertRegex(body, r'<h2 class="h5 mb-1"><a href="/events/'
                               f'{event.id}">Meetup</a></h2>')
        self.assertIn('Town Hall', body)

    def test_empty_state_has_no_avatar(self):
        body = self.body('/my_rsvps')
        self.assertIn('You are not going to any upcoming events yet.', body)
        self.assertEqual(small_avatars(body), [])

    def test_html_in_a_username_stays_escaped(self):
        evil = self.add_user('<u>evil')
        event = self.add_event('Odd host', author=evil)
        self.add_rsvp(event, self.john)
        body = self.body('/my_rsvps')
        self.assertNotIn('<u>evil', body)
        self.assertIn('&lt;u&gt;evil', body)


class AttendeesApiTests(AvatarListsCase):
    def attendees(self, event):
        credentials = b64encode(b'john:test-password').decode()
        token = self.client.post(
            '/api/tokens',
            headers={'Authorization': 'Basic ' + credentials}
        ).get_json()['token']
        response = self.client.get(
            f'/api/events/{event.id}/attendees',
            headers={'Authorization': 'Bearer ' + token})
        self.assertEqual(response.status_code, 200)
        return {u['username']: u for u in response.get_json()['items']}

    def test_avatar_link_follows_the_upload(self):
        event = self.add_event()
        for user in (self.alice, self.bob):
            self.add_rsvp(event, user)
        people = self.attendees(event)
        uploaded = people['alice']['_links']['avatar']
        self.assertIn(f'/avatar/{self.alice.id}', uploaded)
        self.assertIn('s=128', uploaded)
        self.assertNotIn('gravatar', uploaded)
        self.assertEqual(people['bob']['_links']['avatar'],
                         gravatar('bob', 128))


if __name__ == '__main__':
    unittest.main(verbosity=2)
