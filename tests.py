#!/usr/bin/env python
from datetime import datetime, timezone, timedelta
import unittest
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


if __name__ == '__main__':
    unittest.main(verbosity=2)
