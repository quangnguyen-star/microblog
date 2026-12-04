#!/usr/bin/env python
from base64 import b64encode
from hashlib import md5
from io import BytesIO
import unittest
from PIL import Image
import sqlalchemy as sa
from app import create_app, db
from app.avatars import AVATAR_MAX_BYTES, AVATAR_SIZE, MSG_BAD_IMAGE, \
    MSG_TOO_LARGE
from app.models import User
from config import Config

FIELD = 'avatar'
APP_WIDE_LIMIT = Config.MAX_CONTENT_LENGTH
MSG_MISSING = 'must include an avatar file'


class AvatarApiConfig(Config):
    TESTING = True
    SQLALCHEMY_DATABASE_URI = 'sqlite://'


def encode(image, fmt):
    out = BytesIO()
    image.save(out, fmt)
    return out.getvalue()


def png_bytes(color=(255, 0, 0), size=(64, 64)):
    return encode(Image.new('RGB', size, color), 'PNG')


def jpeg_bytes(color=(0, 0, 255), size=(64, 64)):
    return encode(Image.new('RGB', size, color), 'JPEG')


def gif_bytes():
    return encode(Image.new('P', (16, 16), 0), 'GIF')


def pad_to(data, size):
    # Decoders stop at the end of the image, so trailing bytes are harmless.
    return data + b'\0' * (size - len(data))


def gravatar(user, size=128):
    digest = md5(user.email.lower().encode('utf-8')).hexdigest()
    return f'https://www.gravatar.com/avatar/{digest}?d=identicon&s={size}'


class AvatarApiCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(AvatarApiConfig)
        if 'main.avatar_image' not in self.app.view_functions:
            # The real endpoint is built elsewhere; the API only needs
            # something url_for can resolve.
            self.app.add_url_rule('/avatar/<int:id>',
                                  endpoint='main.avatar_image',
                                  view_func=lambda id: '')
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.client = self.app.test_client()
        self.john = self.add_user('john')
        self.susan = self.add_user('susan')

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

    def token(self, user):
        credentials = b64encode(
            (user.username + ':test-password').encode()).decode()
        response = self.client.post(
            '/api/tokens', headers={'Authorization': 'Basic ' + credentials})
        self.assertEqual(response.status_code, 200)
        return response.get_json()['token']

    def auth(self, user):
        return {'Authorization': 'Bearer ' + self.token(user)}

    def put(self, user_id, raw, as_user=None, field=FIELD,
            filename='me.png', headers=None):
        if headers is None:
            headers = self.auth(as_user or self.john)
        return self.client.put(
            '/api/users/%s/avatar' % user_id, headers=headers,
            data={field: (BytesIO(raw), filename)},
            content_type='multipart/form-data')

    def delete(self, user_id, as_user=None, headers=None):
        if headers is None:
            headers = self.auth(as_user or self.john)
        return self.client.delete('/api/users/%s/avatar' % user_id,
                                  headers=headers)

    def stored(self, user):
        row = db.session.execute(sa.select(
            User.avatar_data, User.avatar_updated_at).where(
            User.id == user.id)).one()
        return tuple(row)

    def give_avatar(self, user, color=(0, 255, 0)):
        user.set_avatar(png_bytes(color, (AVATAR_SIZE, AVATAR_SIZE)))
        db.session.commit()
        return self.stored(user)

    def assert_error(self, response, status, error, message=None):
        self.assertEqual(response.status_code, status)
        payload = response.get_json()
        self.assertEqual(payload['error'], error)
        if message is not None:
            self.assertEqual(payload['message'], message)
        else:
            self.assertEqual(set(payload), {'error'})


class PutAvatarTests(AvatarApiCase):
    def test_png_upload_is_stored_and_linked(self):
        response = self.put(self.john.id, png_bytes())
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data['id'], self.john.id)
        self.assertIn(f'/avatar/{self.john.id}', data['_links']['avatar'])
        self.assertTrue(data['_links']['avatar'].startswith('http://'))
        png, updated_at = self.stored(self.john)
        self.assertIsNotNone(updated_at)
        image = Image.open(BytesIO(png))
        self.assertEqual(image.format, 'PNG')
        self.assertEqual(image.size, (AVATAR_SIZE, AVATAR_SIZE))

    def test_jpeg_upload_is_accepted(self):
        response = self.put(self.john.id, jpeg_bytes(), filename='me.jpg')
        self.assertEqual(response.status_code, 200)
        self.assertIn(f'/avatar/{self.john.id}',
                      response.get_json()['_links']['avatar'])
        self.assertEqual(Image.open(BytesIO(self.stored(self.john)[0])).format,
                         'PNG')

    def test_filename_and_content_type_do_not_decide(self):
        response = self.put(self.john.id, jpeg_bytes(), filename='me.txt')
        self.assertEqual(response.status_code, 200)

    def test_response_is_the_user_resource(self):
        put = self.put(self.john.id, png_bytes()).get_json()
        got = self.client.get('/api/users/%d' % self.john.id,
                              headers=self.auth(self.susan)).get_json()
        self.assertEqual(put, got)

    def test_second_upload_replaces_the_first(self):
        self.put(self.john.id, png_bytes((255, 0, 0)))
        first = self.stored(self.john)[0]
        response = self.put(self.john.id, png_bytes((0, 0, 255)))
        self.assertEqual(response.status_code, 200)
        second = self.stored(self.john)[0]
        self.assertNotEqual(first, second)
        pixel = Image.open(BytesIO(second)).convert('RGB').getpixel((10, 10))
        self.assertEqual(pixel, (0, 0, 255))

    def test_exactly_two_megabytes_is_accepted(self):
        raw = pad_to(png_bytes(), AVATAR_MAX_BYTES)
        self.assertEqual(len(raw), AVATAR_MAX_BYTES)
        self.assertEqual(self.put(self.john.id, raw).status_code, 200)

    def test_other_users_avatar_is_untouched(self):
        before = self.give_avatar(self.susan)
        self.put(self.john.id, png_bytes())
        self.assertEqual(self.stored(self.susan), before)

    def test_other_users_id_is_forbidden(self):
        response = self.put(self.susan.id, png_bytes())
        self.assert_error(response, 403, 'Forbidden')
        self.assertEqual(self.stored(self.susan), (None, None))

    def test_forbidden_is_decided_before_the_body_is_read(self):
        headers = self.auth(self.john)
        url = '/api/users/%d/avatar' % self.susan.id
        bodies = [
            {'data': {'avatar': (BytesIO(b'not an image'), 'me.png')},
             'content_type': 'multipart/form-data'},
            {'data': {'other': (BytesIO(png_bytes()), 'me.png')},
             'content_type': 'multipart/form-data'},
            {'json': {'avatar': 'nope'}},
            {'data': b'garbage', 'content_type': 'text/plain'},
            {},
        ]
        for body in bodies:
            response = self.client.put(url, headers=headers, **body)
            self.assert_error(response, 403, 'Forbidden')
        self.assertEqual(self.stored(self.susan), (None, None))

    def test_unknown_user_id_is_forbidden_too(self):
        self.assert_error(self.put(999, png_bytes()), 403, 'Forbidden')

    def test_no_token_or_bad_token_is_unauthorized(self):
        for headers in [{}, {'Authorization': 'Bearer not-a-token'}]:
            response = self.put(self.john.id, png_bytes(), headers=headers)
            self.assert_error(response, 401, 'Unauthorized')
        self.assertEqual(self.stored(self.john), (None, None))

    def test_missing_field_is_a_bad_request(self):
        headers = self.auth(self.john)
        url = '/api/users/%d/avatar' % self.john.id
        for body in [{'data': {'picture': (BytesIO(png_bytes()), 'me.png')},
                      'content_type': 'multipart/form-data'},
                     {'data': {'avatar': 'just text'},
                      'content_type': 'multipart/form-data'},
                     {'json': {'avatar': 'nope'}},
                     {}]:
            response = self.client.put(url, headers=headers, **body)
            self.assert_error(response, 400, 'Bad Request', MSG_MISSING)
        self.assertEqual(self.stored(self.john), (None, None))

    def test_wrong_type_is_a_bad_request_with_the_model_message(self):
        for raw in [b'plain text', b'', gif_bytes(), png_bytes()[:30]]:
            response = self.put(self.john.id, raw)
            self.assert_error(response, 400, 'Bad Request', MSG_BAD_IMAGE)
        self.assertEqual(self.stored(self.john), (None, None))

    def test_over_two_megabytes_is_too_large(self):
        raw = pad_to(png_bytes(), AVATAR_MAX_BYTES + 1)
        response = self.put(self.john.id, raw)
        self.assert_error(response, 413, 'Request Entity Too Large',
                          MSG_TOO_LARGE)
        self.assertEqual(self.stored(self.john), (None, None))

    def test_over_the_app_wide_limit_has_the_same_shape(self):
        raw = pad_to(png_bytes(), APP_WIDE_LIMIT + 1024)
        response = self.put(self.john.id, raw)
        self.assert_error(response, 413, 'Request Entity Too Large',
                          MSG_TOO_LARGE)
        self.assertEqual(self.stored(self.john), (None, None))

    def test_failed_upload_keeps_the_existing_picture(self):
        before = self.give_avatar(self.john)
        for raw in [b'plain text', pad_to(png_bytes(), AVATAR_MAX_BYTES + 1)]:
            self.assertIn(self.put(self.john.id, raw).status_code, (400, 413))
        self.assertEqual(self.stored(self.john), before)


class DeleteAvatarTests(AvatarApiCase):
    def test_delete_own_gives_204_and_restores_the_gravatar(self):
        self.give_avatar(self.john)
        response = self.delete(self.john.id)
        self.assertEqual(response.status_code, 204)
        self.assertEqual(response.data, b'')
        self.assertEqual(self.stored(self.john), (None, None))
        got = self.client.get('/api/users/%d' % self.john.id,
                              headers=self.auth(self.susan)).get_json()
        self.assertEqual(got['_links']['avatar'], gravatar(self.john))

    def test_put_then_delete_round_trip(self):
        self.put(self.john.id, png_bytes())
        self.assertEqual(self.delete(self.john.id).status_code, 204)
        got = self.client.get('/api/users/%d' % self.john.id,
                              headers=self.auth(self.john)).get_json()
        self.assertEqual(got['_links']['avatar'], gravatar(self.john))

    def test_delete_is_idempotent(self):
        headers = self.auth(self.john)
        self.assertEqual(self.delete(self.john.id, headers=headers)
                         .status_code, 204)
        self.give_avatar(self.john)
        for _ in range(2):
            response = self.delete(self.john.id, headers=headers)
            self.assertEqual(response.status_code, 204)
            self.assertEqual(response.data, b'')

    def test_delete_other_users_is_forbidden(self):
        before = self.give_avatar(self.susan)
        self.assert_error(self.delete(self.susan.id), 403, 'Forbidden')
        self.assertEqual(self.stored(self.susan), before)

    def test_delete_leaves_other_users_alone(self):
        before = self.give_avatar(self.susan)
        self.give_avatar(self.john)
        self.delete(self.john.id)
        self.assertEqual(self.stored(self.susan), before)

    def test_delete_without_a_token_is_unauthorized(self):
        before = self.give_avatar(self.john)
        for headers in [{}, {'Authorization': 'Bearer not-a-token'}]:
            response = self.client.delete(
                '/api/users/%d/avatar' % self.john.id, headers=headers)
            self.assert_error(response, 401, 'Unauthorized')
        self.assertEqual(self.stored(self.john), before)


class UnchangedBehaviourTests(AvatarApiCase):
    def test_user_without_an_upload_still_links_the_gravatar(self):
        response = self.client.get('/api/users/%d' % self.john.id,
                                   headers=self.auth(self.susan))
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data['_links']['avatar'], gravatar(self.john))
        self.assertEqual(set(data['_links']),
                         {'self', 'followers', 'following', 'avatar'})

    def test_user_endpoints_keep_their_error_shapes(self):
        self.assert_error(self.client.get('/api/users/%d' % self.john.id),
                          401, 'Unauthorized')
        response = self.client.get('/api/users/999',
                                   headers=self.auth(self.john))
        self.assert_error(response, 404, 'Not Found')


if __name__ == '__main__':
    unittest.main(verbosity=2)
