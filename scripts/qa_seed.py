"""Create the data QA scenarios start from and print one JSON object of ids.

Usage: python qa_seed.py <qa-run-id> <qa-login-email>

Run it from the app's root with the app's own environment (SECRET_KEY,
DATABASE_URL). Only the JSON object goes to stdout; everything else goes to
stderr. It may run more than once per run: every call makes new users, named
after the run plus a per-call nonce, and never assumes an empty database.

Each call creates three users through the app's own models, with a password
hash no password can match: an organizer and an attendee who each have posts,
and a quiet user who has none. It also makes sure the signed-in QA user from
QA_LOGIN_EMAIL exists. The QA user is the same one scripts/qa_mint.py signs in,
and gets the same about_me, so the order the two hooks run in does not matter.

The organizer has upcoming events and a past one, and the QA user has two
upcoming events of its own for the Delete scenarios. The Events page lists
upcoming events soonest first and shows Delete only on the signed-in user's
own, so each call places its upcoming events, the QA user's two first, ahead
of every upcoming event already in the database. The QA user's soonest event
is then the first Delete button on the page, and all of them are on the first
page, even when the seed has already run in this database. That holds for the
newest call only: a later call pushes this one down, and calls that run at the
same moment tie. Page 1 holds 25 events and a full run seeds more than that
(once at login and once per shard), so a scenario that opens an event from the
Events list is marked runs_alone and gets a fresh shard seeded after the rest.

The Event RSVPs suite starts each stage from its own event: the organizer's
events carry the answers that stage starts from (the QA user's own, and the
attendee's and the quiet user's), and the QA user has an event of its own
with two attendees. The answers are written only when the app has an Rsvp
model, so the seed also runs on an app without that feature.

The Advanced post search suite starts from posts the QA user can find by words
no other call shares: a search word made from the per-call nonce, in posts
dated on fixed days of March 2024 (a date filter is then the same on every
run), and a second word shared by 26 posts of the attendee, one more than a
page. The QA user follows the attendee and not the organizer, and has a post
of its own among the matches, so the followed filter has something to keep
and something to drop.

The Profile pictures suite starts from stored pictures, because the QA runner
can only upload text files and so cannot upload a real PNG through the form:
the QA user has an uploaded picture (the start of the Remove picture stage),
and a fourth user, the avatar member, has one too, with a post of their own
(the start of the stage that looks at a member's picture). Both are written
through the app's own User.set_avatar, only when the app has it, so the seed
also runs on an app without that feature.
"""
import contextlib
import json
import os
import re
import secrets
import struct
import sys
import zlib
from datetime import datetime, timedelta, timezone

UNUSABLE_HASH = '!'
QA_EMAIL = re.compile(r'qa\+[^@\s]+@[^@\s]+', re.IGNORECASE)


def slug(text, limit):
    return re.sub(r'[^A-Za-z0-9_-]+', '-', text)[:limit]


def solid_png(side, rgb):
    """A valid side x side RGB PNG of one colour, built without Pillow."""
    def chunk(kind, data):
        body = kind + data
        return (struct.pack('>I', len(data)) + body
                + struct.pack('>I', zlib.crc32(body)))

    rows = (b'\x00' + bytes(rgb) * side) * side
    return (b'\x89PNG\r\n\x1a\n'
            + chunk(b'IHDR', struct.pack('>IIBBBBB', side, side, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(rows))
            + chunk(b'IEND', b''))


def main(args):
    run_id = args[0].strip() if args else ''
    login_email = args[1] if len(args) > 1 else ''
    if not run_id:
        sys.exit('qa_seed: the QA run id is required')
    if not QA_EMAIL.fullmatch(login_email):
        sys.exit('qa_seed: QA_LOGIN_EMAIL must be a qa+* address')

    sys.path.insert(0, os.getcwd())
    import sqlalchemy as sa
    from flask_migrate import upgrade
    from app import create_app, db
    from app.models import Event, Post, User
    try:
        from app.models import Rsvp
    except ImportError:
        Rsvp = None

    run = slug(run_id, 30)
    nonce = secrets.token_hex(3)
    domain = login_email.rsplit('@', 1)[1]
    tag = f'QA RUN {run}'

    def new_user(role):
        # The nonce comes first so no seeded username contains the QA user's,
        # which is qa- plus the run-like part of QA_LOGIN_EMAIL.
        name = f'qa-{nonce}-{role}-{run}'
        user = User(username=name, email=f'qa+{run}-{nonce}-{role}@{domain}',
                    password_hash=UNUSABLE_HASH, about_me=f'{tag} {role}')
        db.session.add(user)
        return user

    def new_post(user, label):
        post = Post(body=f'{tag} {nonce} {label}', author=user)
        db.session.add(post)
        return post

    def new_event(user, label, starts_at):
        event = Event(title=f'{tag} {nonce} {label} event',
                      starts_at=starts_at,
                      location=f'{tag} {nonce} {label} venue',
                      description=f'{tag} {nonce} {label} details',
                      author=user)
        db.session.add(event)
        return event

    def new_dated_post(user, body, when):
        post = Post(body=body, author=user, timestamp=when)
        db.session.add(post)
        return post

    answers = []

    def answer(event, user, status):
        answers.append((event, user, status))

    app = create_app()
    with app.app_context():
        # A fresh QA database has no tables yet. Alembic's progress must not
        # reach stdout, which carries only the JSON object.
        with contextlib.redirect_stdout(sys.stderr):
            upgrade()

        login_user = db.session.scalar(
            sa.select(User).where(User.email == login_email))
        if login_user is None:
            login_user = User(
                username=slug(login_email.split('@', 1)[0], 64),
                email=login_email, password_hash=UNUSABLE_HASH)
            db.session.add(login_user)
        login_user.about_me = login_email

        # The app compares event times with naive UTC now. Events go one step
        # apart, ending a step before the soonest upcoming event there is (or
        # a fortnight out). A step is an hour, or less if that leaves no room.
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        horizon = now + timedelta(days=14)
        soonest = db.session.scalar(
            sa.select(sa.func.min(Event.starts_at)).where(
                Event.starts_at > now))
        base = min(soonest or horizon, horizon)
        upcoming_count = 8
        step = min(timedelta(hours=1), (base - now) / (upcoming_count + 1))

        def nth_soonest(n):
            return base - step * (upcoming_count - n)

        organizer = new_user('organizer')
        attendee = new_user('attendee')
        quiet = new_user('quiet')
        avatar_member = new_user('avatar')
        organizer_post = new_post(organizer, 'organizer first post')
        new_post(organizer, 'organizer second post')
        attendee_post = new_post(attendee, 'attendee first post')
        avatar_post = new_post(avatar_member, 'avatar first post')
        if hasattr(User, 'set_avatar'):
            picture = solid_png(256, (42, 127, 255))
            avatar_member.set_avatar(picture)
            login_user.set_avatar(picture)
        own_event = new_event(login_user, 'own-first', nth_soonest(0))
        own_later_event = new_event(login_user, 'own-later', nth_soonest(1))
        author_event = new_event(login_user, 'author-view', nth_soonest(2))
        upcoming_event = new_event(organizer, 'other-upcoming', nth_soonest(3))
        going_event = new_event(organizer, 'answer-going', nth_soonest(4))
        change_event = new_event(organizer, 'answer-change', nth_soonest(5))
        remove_event = new_event(organizer, 'answer-remove', nth_soonest(6))
        detail_event = new_event(organizer, 'detail-view', nth_soonest(7))
        past_event = new_event(organizer, 'other-past',
                               now - timedelta(days=7))

        # Going counts are kept apart on purpose: no event but the one the QA
        # user is about to answer shows exactly one going, so a "1 going"
        # check finds a single element on the Events page. The QA user is
        # going to the detail event and to its own author event (the two on
        # My RSVPs, soonest first), has turned the organizer's other upcoming
        # event down, and is going to the past one, which My RSVPs leaves out.
        for event in (author_event, detail_event, change_event, remove_event):
            answer(event, attendee, 'going')
            answer(event, quiet, 'going')
        for event in (author_event, detail_event, change_event, remove_event,
                      past_event):
            answer(event, login_user, 'going')
        answer(upcoming_event, login_user, 'not_going')
        if Rsvp is not None:
            db.session.flush()
            db.session.add_all(
                Rsvp(event_id=event.id, user_id=user.id, status=status)
                for event, user, status in answers)

        # Every body holds the search word, so a search for it finds this
        # call's posts and no other call's. The "coffee morning" ones differ
        # in word order and case on purpose. Bodies stay under 140 characters.
        word = f'qs{nonce}'

        def march(date, hour):
            return datetime(2024, 3, date, hour)

        search_bodies = {
            'attendee_early': f'Coffee morning {word} alpha',
            'attendee_late': f'MORNING coffee {word} bravo',
            'organizer_early': f'Coffee morning {word} foxtrot',
            'organizer_late': f'Coffee morning {word} charlie',
            'own': f'Coffee morning {word} delta',
            'unmatched': f'Evening tea {word} echo',
        }
        new_dated_post(attendee, search_bodies['attendee_early'],
                       march(5, 10))
        new_dated_post(attendee, search_bodies['attendee_late'],
                       march(15, 18))
        new_dated_post(organizer, search_bodies['organizer_early'],
                       march(10, 9))
        new_dated_post(organizer, search_bodies['organizer_late'],
                       march(25, 10))
        new_dated_post(login_user, search_bodies['own'], march(20, 10))
        new_dated_post(attendee, search_bodies['unmatched'], march(12, 10))

        # A page holds 25 posts: 26 of them put the oldest alone on page 2.
        page_word = f'pg{nonce}'
        paged_bodies = [f'{page_word} entry {number:02d}'
                        for number in range(1, 27)]
        for number, body in enumerate(paged_bodies, start=1):
            new_dated_post(attendee, body,
                           datetime(2024, 4, 1) + timedelta(minutes=number))

        db.session.flush()
        login_user.follow(attendee)
        db.session.commit()

        out = {
            'organizer_id': organizer.id,
            'organizer_username': organizer.username,
            'organizer_email': organizer.email,
            'organizer_post_id': organizer_post.id,
            'attendee_id': attendee.id,
            'attendee_username': attendee.username,
            'attendee_email': attendee.email,
            'attendee_post_id': attendee_post.id,
            'quiet_id': quiet.id,
            'quiet_username': quiet.username,
            'quiet_email': quiet.email,
            'avatar_user_id': avatar_member.id,
            'avatar_username': avatar_member.username,
            'avatar_post_body': avatar_post.body,
            'login_user_id': login_user.id,
            'login_username': login_user.username,
            'event_id': upcoming_event.id,
            'event_title': upcoming_event.title,
            'event_location': upcoming_event.location,
            'event_description': upcoming_event.description,
            'event_author': organizer.username,
            'past_event_title': past_event.title,
            'own_event_title': own_event.title,
            'own_later_event_title': own_later_event.title,
            'own_later_event_id': own_later_event.id,
            'answer_going_event_id': going_event.id,
            'answer_change_event_id': change_event.id,
            'answer_remove_event_id': remove_event.id,
            'detail_event_id': detail_event.id,
            'detail_event_title': detail_event.title,
            'detail_event_location': detail_event.location,
            'detail_event_description': detail_event.description,
            'detail_event_when': detail_event.starts_at.strftime(
                '%Y-%m-%d %H:%M'),
            'author_event_id': author_event.id,
            'author_event_title': author_event.title,
            'search_word': word,
            'search_attendee_early_body': search_bodies['attendee_early'],
            'search_attendee_late_body': search_bodies['attendee_late'],
            'search_organizer_early_body': search_bodies['organizer_early'],
            'search_organizer_late_body': search_bodies['organizer_late'],
            'search_own_body': search_bodies['own'],
            'search_unmatched_body': search_bodies['unmatched'],
            'page_word': page_word,
            'page_newest_body': paged_bodies[-1],
            'page_oldest_body': paged_bodies[0],
        }
        sys.stdout.write(json.dumps(out) + '\n')


if __name__ == '__main__':
    main(sys.argv[1:])
