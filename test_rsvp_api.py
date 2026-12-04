#!/usr/bin/env python
from base64 import b64encode
from datetime import datetime, timedelta, timezone
import unittest
import sqlalchemy as sa
from app import create_app, db
from app.models import User, Event, Rsvp, RSVP_GOING, RSVP_NOT_GOING
from config import Config


class RsvpApiTestConfig(Config):
    TESTING = True
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class RsvpApiCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(RsvpApiTestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.client = self.app.test_client()
        self.host = self.add_user('host')
        self.susan = self.add_user('susan')
        self.john = self.add_user('john')

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def add_user(self, username):
        u = User(username=username, email=username + '@example.com')
        u.set_password('test-password')
        db.session.add(u)
        db.session.commit()
        return u

    def add_event(self, title='Meetup', description=None, **delta):
        e = Event(title=title, starts_at=utcnow() + timedelta(**delta),
                  location='Town Hall', description=description,
                  author=self.host)
        db.session.add(e)
        db.session.commit()
        return e

    def future(self, title='Meetup', hours=3, **kwargs):
        return self.add_event(title, hours=hours, **kwargs)

    def past(self, title='Old meetup'):
        return self.add_event(title, hours=-3)

    def add_rsvp(self, event, user, status):
        # Bypasses set_rsvp, which refuses past events.
        db.session.add(Rsvp(event=event, user=user, status=status))
        db.session.commit()

    def rsvp_rows(self):
        query = sa.select(Rsvp.event_id, Rsvp.user_id, Rsvp.status).order_by(
            Rsvp.id)
        return [tuple(row) for row in db.session.execute(query)]

    def rsvp_ids(self):
        return list(db.session.scalars(sa.select(Rsvp.id).order_by(Rsvp.id)))

    def token(self, user):
        credentials = b64encode(
            (user.username + ':test-password').encode()).decode()
        response = self.client.post(
            '/api/tokens', headers={'Authorization': 'Basic ' + credentials})
        self.assertEqual(response.status_code, 200)
        return response.get_json()['token']

    def auth(self, user):
        return {'Authorization': 'Bearer ' + self.token(user)}

    def get(self, url, user=None, **kwargs):
        headers = self.auth(user or self.susan)
        return self.client.get(url, headers=headers, **kwargs)

    def rsvp(self, event_id, body, user=None):
        headers = self.auth(user or self.susan)
        return self.client.post('/api/events/%s/rsvp' % event_id, json=body,
                                headers=headers)

    def assert_error(self, response, status, error, message=None):
        self.assertEqual(response.status_code, status)
        payload = response.get_json()
        self.assertEqual(payload['error'], error)
        if message is not None:
            self.assertEqual(payload['message'], message)
        else:
            self.assertEqual(set(payload), {'error'})


class AuthTests(RsvpApiCase):
    def test_all_endpoints_require_a_token(self):
        e = self.future()
        for method, url in [('get', '/api/events'),
                            ('get', '/api/events/%d/attendees' % e.id),
                            ('post', '/api/events/%d/rsvp' % e.id)]:
            for headers in [{}, {'Authorization': 'Bearer not-a-token'}]:
                response = getattr(self.client, method)(url, headers=headers)
                self.assert_error(response, 401, 'Unauthorized')

    def test_revoked_token_is_refused(self):
        headers = self.auth(self.susan)
        self.client.delete('/api/tokens', headers=headers)
        self.assert_error(self.client.get('/api/events', headers=headers),
                          401, 'Unauthorized')

    def test_existing_user_endpoints_are_unchanged(self):
        self.assert_error(self.client.get('/api/users'), 401, 'Unauthorized')
        response = self.get('/api/users')
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data['_meta']['total_items'], 3)
        self.assertEqual(data['_links']['self'],
                         '/api/users?page=1&per_page=10')
        self.assert_error(self.get('/api/users/999'), 404, 'Not Found')


class ListEventsTests(RsvpApiCase):
    def test_empty_list(self):
        response = self.get('/api/events')
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data['items'], [])
        self.assertEqual(data['_meta'], {'page': 1, 'per_page': 10,
                                         'total_pages': 0, 'total_items': 0})
        self.assertEqual(data['_links'], {
            'self': '/api/events?page=1&per_page=10',
            'next': None, 'prev': None})

    def test_event_json_shape(self):
        e = Event(title='Spring Meetup', location='Town Hall',
                  description='Bring a friend', author=self.host,
                  starts_at=datetime(2030, 5, 17, 18, 30))
        db.session.add(e)
        db.session.commit()
        self.add_rsvp(e, self.susan, RSVP_GOING)
        self.add_rsvp(e, self.john, RSVP_NOT_GOING)
        data = self.get('/api/events').get_json()
        self.assertEqual(data['items'], [{
            'id': e.id,
            'title': 'Spring Meetup',
            'starts_at': '2030-05-17T18:30:00+00:00',
            'location': 'Town Hall',
            'description': 'Bring a friend',
            'author': {'id': self.host.id, 'username': 'host'},
            'going_count': 1,
            '_links': {
                'attendees': '/api/events/%d/attendees' % e.id,
                'rsvp': '/api/events/%d/rsvp' % e.id,
            },
        }])

    def test_missing_description_is_null(self):
        self.future()
        item = self.get('/api/events').get_json()['items'][0]
        self.assertIn('description', item)
        self.assertIsNone(item['description'])

    def test_only_upcoming_events_ordered_by_start_then_id(self):
        later = self.future('Later', hours=9)
        first = self.future('First', hours=2)
        tie_a = self.add_event('Tie A', hours=5)
        tie_b = self.add_event('Tie B', hours=5)
        tie_b.starts_at = tie_a.starts_at
        db.session.commit()
        self.past()
        data = self.get('/api/events').get_json()
        self.assertEqual([i['id'] for i in data['items']],
                         [first.id, tie_a.id, tie_b.id, later.id])
        self.assertEqual(data['_meta']['total_items'], 4)

    def test_going_counts_count_only_going_rsvps(self):
        busy = self.future('Busy', hours=2)
        quiet = self.future('Quiet', hours=3)
        empty = self.future('Empty', hours=4)
        self.add_rsvp(busy, self.susan, RSVP_GOING)
        self.add_rsvp(busy, self.john, RSVP_GOING)
        self.add_rsvp(quiet, self.susan, RSVP_GOING)
        self.add_rsvp(quiet, self.john, RSVP_NOT_GOING)
        items = self.get('/api/events').get_json()['items']
        self.assertEqual({i['id']: i['going_count'] for i in items},
                         {busy.id: 2, quiet.id: 1, empty.id: 0})

    def test_going_counts_come_from_one_query_per_page(self):
        events = [self.future('Event %d' % n, hours=n + 1) for n in range(5)]
        for event in events:
            self.add_rsvp(event, self.susan, RSVP_GOING)
        headers = self.auth(self.susan)
        statements = []

        def record(conn, cursor, statement, *args):
            statements.append(statement)

        sa.event.listen(db.engine, 'before_cursor_execute', record)
        try:
            response = self.client.get('/api/events', headers=headers)
        finally:
            sa.event.remove(db.engine, 'before_cursor_execute', record)
        self.assertEqual(len(response.get_json()['items']), 5)
        rsvp_queries = [s for s in statements if 'rsvp' in s.lower()]
        self.assertEqual(len(rsvp_queries), 1)
        self.assertIn('GROUP BY', rsvp_queries[0].upper())

    def test_pagination_links_and_meta(self):
        events = [self.future('Event %d' % n, hours=n + 1) for n in range(5)]
        data = self.get('/api/events?page=2&per_page=2').get_json()
        self.assertEqual([i['id'] for i in data['items']],
                         [events[2].id, events[3].id])
        self.assertEqual(data['_meta'], {'page': 2, 'per_page': 2,
                                         'total_pages': 3, 'total_items': 5})
        self.assertEqual(data['_links'], {
            'self': '/api/events?page=2&per_page=2',
            'next': '/api/events?page=3&per_page=2',
            'prev': '/api/events?page=1&per_page=2'})
        last = self.get('/api/events?page=3&per_page=2').get_json()
        self.assertEqual([i['id'] for i in last['items']], [events[4].id])
        self.assertIsNone(last['_links']['next'])

    def test_per_page_defaults_to_10_and_is_capped_at_100(self):
        self.assertEqual(
            self.get('/api/events').get_json()['_meta']['per_page'], 10)
        self.assertEqual(
            self.get('/api/events?per_page=500').get_json()['_meta'][
                'per_page'], 100)

    def test_page_past_the_end_is_empty_not_an_error(self):
        self.future()
        response = self.get('/api/events?page=9')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['items'], [])


class AttendeesTests(RsvpApiCase):
    def test_lists_going_users_ordered_by_username(self):
        e = self.future()
        self.add_rsvp(e, self.susan, RSVP_GOING)
        self.add_rsvp(e, self.john, RSVP_GOING)
        self.add_rsvp(e, self.host, RSVP_NOT_GOING)
        response = self.get('/api/events/%d/attendees' % e.id)
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual([u['username'] for u in data['items']],
                         ['john', 'susan'])
        self.assertEqual(data['_meta']['total_items'], 2)
        with self.app.test_request_context():
            expected = self.john.to_dict()
        self.assertEqual(data['items'][0], expected)

    def test_event_without_attendees(self):
        e = self.future()
        data = self.get('/api/events/%d/attendees' % e.id).get_json()
        self.assertEqual(data['items'], [])
        self.assertEqual(data['_meta']['total_items'], 0)

    def test_past_event_still_returns_its_attendees(self):
        e = self.past()
        self.add_rsvp(e, self.susan, RSVP_GOING)
        response = self.get('/api/events/%d/attendees' % e.id)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [u['username'] for u in response.get_json()['items']], ['susan'])

    def test_unknown_event_is_404(self):
        self.assert_error(self.get('/api/events/999/attendees'), 404,
                          'Not Found')

    def test_pagination_keeps_the_event_id_in_links(self):
        e = self.future()
        for user in (self.host, self.susan, self.john):
            self.add_rsvp(e, user, RSVP_GOING)
        base = '/api/events/%d/attendees' % e.id
        data = self.get(base + '?per_page=2').get_json()
        self.assertEqual([u['username'] for u in data['items']],
                         ['host', 'john'])
        self.assertEqual(data['_meta']['total_pages'], 2)
        self.assertEqual(data['_links']['self'],
                         base + '?page=1&per_page=2')
        self.assertEqual(data['_links']['next'],
                         base + '?page=2&per_page=2')
        self.assertIsNone(data['_links']['prev'])


class RsvpTests(RsvpApiCase):
    def test_going_creates_the_rsvp_for_the_token_user(self):
        e = self.future()
        response = self.rsvp(e.id, {'status': 'going'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {
            'event_id': e.id, 'user_id': self.susan.id, 'status': 'going',
            'going_count': 1})
        self.assertEqual(self.rsvp_rows(),
                         [(e.id, self.susan.id, RSVP_GOING)])

    def test_not_going_is_recorded_but_not_counted(self):
        e = self.future()
        response = self.rsvp(e.id, {'status': 'not_going'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['status'], 'not_going')
        self.assertEqual(response.get_json()['going_count'], 0)
        self.assertEqual(self.rsvp_rows(),
                         [(e.id, self.susan.id, RSVP_NOT_GOING)])

    def test_going_count_includes_other_members(self):
        e = self.future()
        self.add_rsvp(e, self.john, RSVP_GOING)
        response = self.rsvp(e.id, {'status': 'going'})
        self.assertEqual(response.get_json()['going_count'], 2)

    def test_repeat_post_is_idempotent(self):
        e = self.future()
        first = self.rsvp(e.id, {'status': 'going'})
        second = self.rsvp(e.id, {'status': 'going'})
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.get_json(), first.get_json())
        self.assertEqual(second.get_json()['going_count'], 1)
        self.assertEqual(len(self.rsvp_rows()), 1)

    def test_changed_status_updates_the_same_row(self):
        e = self.future()
        self.rsvp(e.id, {'status': 'going'})
        row_ids = self.rsvp_ids()
        response = self.rsvp(e.id, {'status': 'not_going'})
        self.assertEqual(response.get_json()['going_count'], 0)
        self.assertEqual(self.rsvp_ids(), row_ids)
        self.assertEqual(self.rsvp_rows(),
                         [(e.id, self.susan.id, RSVP_NOT_GOING)])
        response = self.rsvp(e.id, {'status': 'going'})
        self.assertEqual(response.get_json()['going_count'], 1)
        self.assertEqual(self.rsvp_ids(), row_ids)

    def test_rsvp_shows_up_in_the_event_and_attendee_lists(self):
        e = self.future()
        self.rsvp(e.id, {'status': 'going'})
        items = self.get('/api/events').get_json()['items']
        self.assertEqual(items[0]['going_count'], 1)
        attendees = self.get('/api/events/%d/attendees' % e.id).get_json()
        self.assertEqual([u['username'] for u in attendees['items']],
                         ['susan'])

    def test_user_id_in_the_body_is_ignored(self):
        e = self.future()
        response = self.rsvp(e.id, {'status': 'going',
                                    'user_id': self.john.id})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['user_id'], self.susan.id)
        self.assertEqual(self.rsvp_rows(),
                         [(e.id, self.susan.id, RSVP_GOING)])

    def test_user_id_alone_is_not_enough(self):
        e = self.future()
        response = self.rsvp(e.id, {'user_id': self.john.id})
        self.assert_error(response, 400, 'Bad Request')
        self.assertEqual(self.rsvp_rows(), [])

    def test_missing_or_non_object_body_is_400(self):
        e = self.future()
        headers = self.auth(self.susan)
        url = '/api/events/%d/rsvp' % e.id
        responses = [
            self.client.post(url, headers=headers),
            self.client.post(url, headers=headers, data='status=going'),
            self.client.post(url, headers=headers, data='{not json',
                             content_type='application/json'),
            self.rsvp(e.id, ['going']),
            self.rsvp(e.id, 'going'),
            self.rsvp(e.id, None),
        ]
        for response in responses:
            self.assert_error(response, 400, 'Bad Request',
                              'must include a JSON object with a status '
                              'field')
        self.assertEqual(self.rsvp_rows(), [])

    def test_missing_or_bad_status_is_400(self):
        e = self.future()
        for body in [{}, {'status': None}, {'status': ''},
                     {'status': 'maybe'}, {'status': 'GOING'},
                     {'status': 1}, {'status': ['going']},
                     {'status': {'going': True}}]:
            response = self.rsvp(e.id, body)
            self.assert_error(response, 400, 'Bad Request',
                              'status must be one of: going, not_going')
        self.assertEqual(self.rsvp_rows(), [])

    def test_past_event_is_400_and_writes_nothing(self):
        e = self.past()
        response = self.rsvp(e.id, {'status': 'going'})
        self.assert_error(response, 400, 'Bad Request',
                          'cannot RSVP to a past event')
        self.assertEqual(self.rsvp_rows(), [])

    def test_past_event_keeps_an_existing_rsvp_untouched(self):
        e = self.past()
        self.add_rsvp(e, self.susan, RSVP_GOING)
        response = self.rsvp(e.id, {'status': 'not_going'})
        self.assert_error(response, 400, 'Bad Request',
                          'cannot RSVP to a past event')
        self.assertEqual(self.rsvp_rows(),
                         [(e.id, self.susan.id, RSVP_GOING)])

    def test_unknown_event_is_404(self):
        self.assert_error(self.rsvp(999, {'status': 'going'}), 404,
                          'Not Found')
        self.assertEqual(self.rsvp_rows(), [])

    def test_no_token_is_401_and_writes_nothing(self):
        e = self.future()
        response = self.client.post('/api/events/%d/rsvp' % e.id,
                                    json={'status': 'going'})
        self.assert_error(response, 401, 'Unauthorized')
        self.assertEqual(self.rsvp_rows(), [])

    def test_there_is_no_remove_endpoint(self):
        e = self.future()
        self.rsvp(e.id, {'status': 'going'})
        response = self.client.delete('/api/events/%d/rsvp' % e.id,
                                      headers=self.auth(self.susan))
        self.assertEqual(response.status_code, 405)
        self.assertEqual(len(self.rsvp_rows()), 1)

    def test_each_member_gets_their_own_row(self):
        e = self.future()
        self.rsvp(e.id, {'status': 'going'}, user=self.susan)
        response = self.rsvp(e.id, {'status': 'going'}, user=self.john)
        self.assertEqual(response.get_json()['user_id'], self.john.id)
        self.assertEqual(response.get_json()['going_count'], 2)
        self.assertEqual(len(self.rsvp_rows()), 2)


if __name__ == '__main__':
    unittest.main(verbosity=2)
