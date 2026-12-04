#!/usr/bin/env python
from base64 import b64encode
from datetime import datetime, timedelta
import unittest
from urllib.parse import parse_qs, urlsplit
import sqlalchemy as sa
from app import create_app, db
from app.models import Bookmark, Post, User
from config import Config

T0 = datetime(2026, 12, 1, 9, 0, 0)


class BookmarkApiTestConfig(Config):
    TESTING = True
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None


def split_link(url):
    parts = urlsplit(url)
    query = {k: v[0] for k, v in parse_qs(parts.query).items()}
    return parts.path, query


class BookmarkApiCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(BookmarkApiTestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.client = self.app.test_client()
        self.author = self.add_user('author')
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

    def add_post(self, body='hello', author=None):
        p = Post(body=body, author=author or self.author)
        db.session.add(p)
        db.session.commit()
        return p

    def save(self, user, post, minutes):
        # Bypasses User.bookmark so a test can choose the timestamp.
        db.session.add(Bookmark(user=user, post=post,
                                timestamp=T0 + timedelta(minutes=minutes)))
        db.session.commit()

    def bookmark_rows(self):
        query = sa.select(Bookmark.user_id, Bookmark.post_id).order_by(
            Bookmark.id)
        return [tuple(row) for row in db.session.execute(query)]

    def token(self, user):
        credentials = b64encode(
            (user.username + ':test-password').encode()).decode()
        response = self.client.post(
            '/api/tokens', headers={'Authorization': 'Basic ' + credentials})
        self.assertEqual(response.status_code, 200)
        return response.get_json()['token']

    def auth(self, user):
        return {'Authorization': 'Bearer ' + self.token(user)}

    def get(self, url, user=None):
        return self.client.get(url, headers=self.auth(user or self.susan))

    def bookmark(self, post_id, user=None):
        return self.client.post('/api/posts/%s/bookmark' % post_id,
                                headers=self.auth(user or self.susan))

    def unbookmark(self, post_id, user=None):
        return self.client.delete('/api/posts/%s/bookmark' % post_id,
                                  headers=self.auth(user or self.susan))

    def bodies(self, response):
        self.assertEqual(response.status_code, 200)
        return [item['body'] for item in response.get_json()['items']]

    def assert_error(self, response, status, error):
        self.assertEqual(response.status_code, status)
        self.assertEqual(response.get_json(), {'error': error})

    def save_twelve(self, user=None):
        """Twelve posts saved in an order unrelated to their creation order.

        Returns the bodies, most recently saved first.
        """
        user = user or self.susan
        posts = [self.add_post('post %d' % i) for i in range(12)]
        order = [3, 11, 0, 7, 5, 9, 1, 10, 2, 8, 4, 6]
        for minutes, index in enumerate(order):
            self.save(user, posts[index], minutes)
        return ['post %d' % i for i in reversed(order)]


class AuthTests(BookmarkApiCase):
    def test_all_routes_require_a_token(self):
        p = self.add_post()
        for method, url in [
                ('get', '/api/bookmarks'),
                ('get', '/api/users/%d/bookmarks' % self.susan.id),
                ('post', '/api/posts/%d/bookmark' % p.id),
                ('delete', '/api/posts/%d/bookmark' % p.id)]:
            for headers in [{}, {'Authorization': 'Bearer not-a-token'}]:
                response = getattr(self.client, method)(url, headers=headers)
                self.assert_error(response, 401, 'Unauthorized')
        self.assertEqual(self.bookmark_rows(), [])

    def test_a_token_is_checked_before_the_post_is_looked_up(self):
        for method in ('post', 'delete'):
            response = getattr(self.client, method)('/api/posts/999/bookmark')
            self.assert_error(response, 401, 'Unauthorized')

    def test_revoked_token_is_refused(self):
        headers = self.auth(self.susan)
        self.client.delete('/api/tokens', headers=headers)
        self.assert_error(self.client.get('/api/bookmarks', headers=headers),
                          401, 'Unauthorized')
        self.assert_error(
            self.client.get('/api/users/%d/bookmarks' % self.susan.id,
                            headers=headers), 401, 'Unauthorized')


class ListTests(BookmarkApiCase):
    def test_empty_list(self):
        data = self.get('/api/bookmarks').get_json()
        self.assertEqual(data['items'], [])
        self.assertEqual(data['_meta'], {'page': 1, 'per_page': 10,
                                         'total_pages': 0, 'total_items': 0})
        self.assertIsNone(data['_links']['next'])
        self.assertIsNone(data['_links']['prev'])

    def test_twelve_saved_posts_across_three_pages(self):
        expected = self.save_twelve()
        data = self.get('/api/bookmarks?per_page=5').get_json()
        self.assertEqual(data['_meta'], {'page': 1, 'per_page': 5,
                                         'total_pages': 3, 'total_items': 12})
        self.assertEqual([i['body'] for i in data['items']], expected[:5])
        self.assertIsNotNone(data['_links']['next'])
        self.assertIsNone(data['_links']['prev'])

        response = self.get('/api/bookmarks?page=2&per_page=5')
        self.assertEqual(self.bodies(response), expected[5:10])
        links = response.get_json()['_links']
        self.assertIsNotNone(links['next'])
        self.assertIsNotNone(links['prev'])

        data = self.get('/api/bookmarks?page=3&per_page=5').get_json()
        self.assertEqual([i['body'] for i in data['items']], expected[10:])
        self.assertIsNone(data['_links']['next'])
        self.assertIsNotNone(data['_links']['prev'])

    def test_links_point_at_the_neighbouring_pages(self):
        self.save_twelve()
        links = self.get('/api/bookmarks?page=2&per_page=5').get_json()[
            '_links']
        self.assertEqual(split_link(links['self']),
                         ('/api/bookmarks', {'page': '2', 'per_page': '5'}))
        self.assertEqual(split_link(links['next']),
                         ('/api/bookmarks', {'page': '3', 'per_page': '5'}))
        self.assertEqual(split_link(links['prev']),
                         ('/api/bookmarks', {'page': '1', 'per_page': '5'}))

    def test_the_next_link_can_be_followed(self):
        expected = self.save_twelve()
        first = self.get('/api/bookmarks?per_page=5').get_json()
        response = self.get(first['_links']['next'])
        self.assertEqual(self.bodies(response), expected[5:10])

    def test_default_page_size_is_ten(self):
        expected = self.save_twelve()
        data = self.get('/api/bookmarks').get_json()
        self.assertEqual(data['_meta']['page'], 1)
        self.assertEqual(data['_meta']['per_page'], 10)
        self.assertEqual(data['_meta']['total_pages'], 2)
        self.assertEqual([i['body'] for i in data['items']], expected[:10])

    def test_page_size_is_capped_at_one_hundred(self):
        data = self.get('/api/bookmarks?per_page=500').get_json()
        self.assertEqual(data['_meta']['per_page'], 100)

    def test_a_page_past_the_end_is_empty(self):
        self.save_twelve()
        data = self.get('/api/bookmarks?page=9&per_page=5').get_json()
        self.assertEqual(data['items'], [])
        self.assertEqual(data['_meta']['total_items'], 12)
        self.assertIsNone(data['_links']['next'])

    def test_items_are_the_posts_as_the_posts_api_shows_them(self):
        older = self.add_post('older', author=self.john)
        newer = self.add_post('newer')
        self.save(self.susan, older, 0)
        self.save(self.susan, newer, 1)
        items = self.get('/api/bookmarks').get_json()['items']
        self.assertEqual(items, [newer.to_dict(), older.to_dict()])
        self.assertEqual(items[1]['author'],
                         {'id': self.john.id, 'username': 'john'})

    def test_most_recently_saved_comes_first_not_most_recently_posted(self):
        first = self.add_post('first')
        second = self.add_post('second')
        self.save(self.susan, second, 0)
        self.save(self.susan, first, 1)
        self.assertEqual(self.bodies(self.get('/api/bookmarks')),
                         ['first', 'second'])

    def test_saving_through_the_api_lists_the_latest_save_first(self):
        posts = [self.add_post('post %d' % i) for i in range(4)]
        for index in (2, 0, 3, 1):
            self.assertEqual(self.bookmark(posts[index].id).status_code, 204)
        self.assertEqual(self.bodies(self.get('/api/bookmarks')),
                         ['post 1', 'post 3', 'post 0', 'post 2'])

    def test_one_users_bookmarks_never_appear_in_another_list(self):
        mine = self.add_post('mine')
        theirs = self.add_post('theirs')
        self.save(self.susan, mine, 0)
        self.save(self.john, theirs, 1)
        self.assertEqual(self.bodies(self.get('/api/bookmarks')), ['mine'])
        self.assertEqual(
            self.bodies(self.get('/api/bookmarks', user=self.john)),
            ['theirs'])
        self.assertEqual(
            self.get('/api/bookmarks', user=self.author).get_json()['items'],
            [])

    def test_a_post_saved_by_two_users_shows_in_both_lists(self):
        p = self.add_post('popular')
        self.save(self.susan, p, 0)
        self.save(self.john, p, 1)
        self.assertEqual(self.bodies(self.get('/api/bookmarks')),
                         ['popular'])
        self.assertEqual(
            self.bodies(self.get('/api/bookmarks', user=self.john)),
            ['popular'])


class UserListTests(BookmarkApiCase):
    def test_own_id_returns_the_same_list_as_api_bookmarks(self):
        self.save_twelve()
        mine = self.get('/api/users/%d/bookmarks?per_page=5' % self.susan.id)
        plain = self.get('/api/bookmarks?per_page=5')
        self.assertEqual(mine.status_code, 200)
        self.assertEqual(mine.get_json()['items'], plain.get_json()['items'])
        self.assertEqual(mine.get_json()['_meta'], plain.get_json()['_meta'])

    def test_links_carry_the_user_id(self):
        self.save_twelve()
        url = '/api/users/%d/bookmarks' % self.susan.id
        links = self.get(url + '?page=2&per_page=5').get_json()['_links']
        self.assertEqual(split_link(links['self']),
                         (url, {'page': '2', 'per_page': '5'}))
        self.assertEqual(split_link(links['next']),
                         (url, {'page': '3', 'per_page': '5'}))
        self.assertEqual(split_link(links['prev']),
                         (url, {'page': '1', 'per_page': '5'}))

    def test_another_users_list_is_forbidden_and_leaks_nothing(self):
        p = self.add_post('private to john')
        self.save(self.john, p, 0)
        response = self.get('/api/users/%d/bookmarks' % self.john.id)
        self.assert_error(response, 403, 'Forbidden')
        self.assertNotIn(b'private to john', response.data)

    def test_an_unknown_id_is_forbidden_not_missing(self):
        response = self.get('/api/users/9999/bookmarks')
        self.assert_error(response, 403, 'Forbidden')

    def test_the_id_check_comes_before_pagination(self):
        self.save(self.john, self.add_post(), 0)
        response = self.get(
            '/api/users/%d/bookmarks?page=1&per_page=100' % self.john.id)
        self.assert_error(response, 403, 'Forbidden')


class BookmarkTests(BookmarkApiCase):
    def test_post_saves_the_post(self):
        p = self.add_post()
        response = self.bookmark(p.id)
        self.assertEqual(response.status_code, 204)
        self.assertEqual(response.data, b'')
        self.assertEqual(self.bookmark_rows(), [(self.susan.id, p.id)])

    def test_post_is_idempotent(self):
        p = self.add_post()
        for _ in range(3):
            response = self.bookmark(p.id)
            self.assertEqual(response.status_code, 204)
            self.assertEqual(response.data, b'')
        self.assertEqual(self.bookmark_rows(), [(self.susan.id, p.id)])
        data = self.get('/api/bookmarks').get_json()
        self.assertEqual(data['_meta']['total_items'], 1)

    def test_saving_again_keeps_the_original_place_in_the_list(self):
        first = self.add_post('first')
        second = self.add_post('second')
        self.bookmark(first.id)
        self.bookmark(second.id)
        self.bookmark(first.id)
        self.assertEqual(self.bodies(self.get('/api/bookmarks')),
                         ['second', 'first'])

    def test_delete_removes_the_bookmark(self):
        p = self.add_post()
        self.save(self.susan, p, 0)
        response = self.unbookmark(p.id)
        self.assertEqual(response.status_code, 204)
        self.assertEqual(response.data, b'')
        self.assertEqual(self.bookmark_rows(), [])
        self.assertEqual(self.get('/api/bookmarks').get_json()['items'], [])

    def test_delete_is_idempotent(self):
        p = self.add_post()
        self.save(self.susan, p, 0)
        for _ in range(3):
            response = self.unbookmark(p.id)
            self.assertEqual(response.status_code, 204)
            self.assertEqual(response.data, b'')
        self.assertEqual(self.bookmark_rows(), [])

    def test_delete_of_a_post_never_saved_is_204(self):
        p = self.add_post()
        response = self.unbookmark(p.id)
        self.assertEqual(response.status_code, 204)
        self.assertEqual(response.data, b'')

    def test_post_then_delete_then_post_again(self):
        p = self.add_post()
        self.assertEqual(self.bookmark(p.id).status_code, 204)
        self.assertEqual(self.unbookmark(p.id).status_code, 204)
        self.assertEqual(self.bookmark_rows(), [])
        self.assertEqual(self.bookmark(p.id).status_code, 204)
        self.assertEqual(self.bookmark_rows(), [(self.susan.id, p.id)])

    def test_unknown_post_is_404_on_both(self):
        self.assert_error(self.bookmark(9999), 404, 'Not Found')
        self.assert_error(self.unbookmark(9999), 404, 'Not Found')
        self.assertEqual(self.bookmark_rows(), [])

    def test_each_user_gets_their_own_bookmark(self):
        p = self.add_post()
        self.bookmark(p.id, user=self.susan)
        self.bookmark(p.id, user=self.john)
        self.assertEqual(self.bookmark_rows(),
                         [(self.susan.id, p.id), (self.john.id, p.id)])

    def test_delete_only_removes_the_callers_bookmark(self):
        p = self.add_post()
        self.save(self.susan, p, 0)
        self.save(self.john, p, 1)
        self.unbookmark(p.id, user=self.susan)
        self.assertEqual(self.bookmark_rows(), [(self.john.id, p.id)])
        self.assertEqual(
            self.bodies(self.get('/api/bookmarks', user=self.john)),
            ['hello'])

    def test_a_users_own_post_can_be_saved(self):
        p = self.add_post('my own', author=self.susan)
        self.assertEqual(self.bookmark(p.id).status_code, 204)
        self.assertEqual(self.bodies(self.get('/api/bookmarks')), ['my own'])

    def test_other_methods_are_not_allowed(self):
        p = self.add_post()
        headers = self.auth(self.susan)
        for method in ('get', 'put', 'patch'):
            response = getattr(self.client, method)(
                '/api/posts/%d/bookmark' % p.id, headers=headers)
            self.assertEqual(response.status_code, 405)
        for method in ('post', 'put', 'delete'):
            response = getattr(self.client, method)('/api/bookmarks',
                                                    headers=headers)
            self.assertEqual(response.status_code, 405)
        self.assertEqual(self.bookmark_rows(), [])


class ExistingRoutesTests(BookmarkApiCase):
    def test_user_routes_are_unchanged(self):
        self.assertEqual(self.get('/api/users').status_code, 200)
        response = self.get('/api/users/%d' % self.susan.id)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['username'], 'susan')


if __name__ == '__main__':
    unittest.main(verbosity=2)
