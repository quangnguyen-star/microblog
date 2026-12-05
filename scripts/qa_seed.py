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

The Report a post suite starts from reports the other members made, all filed
through the app's own User.report_post and resolved through Report.hide, only
when the app has them. Each call makes: a followed author with a visible post
and a hidden one that share a search word (the Home, Explore, profile and
search checks), a post of the QA user dated ahead of the others (its own post
has no Report link), an author with three posts the QA user reports or has
already reported, and three open reports for the moderator stages (one to read
in the queue, one to dismiss, one to hide) plus a fourth that only a refused
non-moderator ever touches. The open reports are dated just before the oldest
open report there already is, so they are on page 1 of the queue whenever the
scenario runs alone. Once per QA user it also makes a post of the QA user that
a moderator hid, so the author's own "Hidden by a moderator" mark is on one
post only.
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
SAVED_PAGES_COUNT = 26


def saved_page_body(number):
    return f'bmpages entry {number:02d}'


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
    from sqlalchemy.exc import IntegrityError
    from app.models import Event, Message, Post, User
    try:
        from app.models import Rsvp
    except ImportError:
        Rsvp = None
    try:
        from app.models import Bookmark
    except ImportError:
        Bookmark = None
    try:
        from app.models import Report
    except ImportError:
        Report = None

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

    def ensure_saved_pages(login_user):
        """Make, once per QA user, the 26 posts the Saved paging stage reads.

        They are all saved by the QA user, and their bookmarks are dated in
        2001 in the reverse order of the posts, so every other bookmark of the
        QA user is newer and the oldest saved post is the newest post. A
        concurrent call finds the author already there, or loses the race on
        the unique username and leaves the work to the winner, which writes the
        author, the posts and the bookmarks in one transaction.
        """
        name = f'qa-bmpages-{login_user.id}'
        if db.session.scalar(sa.select(User.id).where(User.username == name)):
            return
        author = User(username=name,
                      email=f'qa+bmpages-{login_user.id}@{domain}',
                      password_hash=UNUSABLE_HASH,
                      about_me=f'{tag} saved pages')
        db.session.add(author)
        try:
            db.session.flush()
        except IntegrityError:
            db.session.rollback()
            return
        pages = []
        for number in range(1, SAVED_PAGES_COUNT + 1):
            when = datetime(2024, 6, 1) + timedelta(minutes=number)
            post = Post(body=saved_page_body(number), author=author,
                        timestamp=when)
            db.session.add(post)
            pages.append(post)
        db.session.flush()
        for number, post in enumerate(pages, start=1):
            db.session.add(Bookmark(
                user_id=login_user.id, post_id=post.id,
                timestamp=datetime(2001, 1, 1)
                + timedelta(minutes=SAVED_PAGES_COUNT + 1 - number)))
        db.session.commit()

    def ensure_hidden_own_post(login_user):
        """Make, once per QA user, a post of theirs a moderator hid.

        Every hidden post the author sees carries the mark, so a profile with
        two of them would show it twice and no locator could name one. The
        marker user is unique per QA user: a concurrent call loses the race on
        the username and leaves the work to the winner. The body is the same
        on every call, so the loser prints it too.
        """
        body = f'rphiddenown{login_user.id}'
        name = f'qa-rphide-{login_user.id}'
        if db.session.scalar(sa.select(User.id).where(User.username == name)):
            return body
        marker = User(username=name,
                      email=f'qa+rphide-{login_user.id}@{domain}',
                      password_hash=UNUSABLE_HASH, about_me=f'{tag} hider')
        db.session.add(marker)
        try:
            db.session.flush()
        except IntegrityError:
            db.session.rollback()
            return body
        post = Post(body=body, author=login_user,
                    timestamp=datetime(2024, 5, 1))
        db.session.add(post)
        db.session.flush()
        marker.report_post(post, 'spam', None).hide()
        return body

    def seed_reports(login_user, now):
        """File the reports the Report a post suite starts from and return the
        ids and texts it reads. Every report goes through the app's own
        code."""
        ahead = now + timedelta(days=2)
        view_author = new_user('rpview')
        poster = new_user('rppost')
        queue_author = new_user('rpq1a')
        queue_reporter = new_user('rpq1r')
        dismiss_author = new_user('rpq2a')
        hide_author = new_user('rpq3a')
        flagger = new_user('rpflag')
        word = f'rpw{nonce}'
        view_post = new_dated_post(
            view_author, f'{tag} {nonce} rpvisible {word}', ahead)
        gone_post = new_dated_post(
            view_author, f'{tag} {nonce} rpgone {word}',
            ahead - timedelta(minutes=1))
        own_post = new_dated_post(
            login_user, f'{tag} {nonce} rpown', ahead - timedelta(minutes=2))
        send_post = new_post(poster, 'rpsend')
        nonote_post = new_post(poster, 'rpnonote')
        dup_post = new_post(poster, 'rpdup')
        queue_post = new_post(queue_author, 'rpqueue')
        dismiss_post = new_post(dismiss_author, 'rpdismiss')
        hide_post = new_post(hide_author, 'rphide')
        keep_post = new_post(hide_author, 'rpkeep')
        forbid_post = new_post(poster, 'rpforbid')
        queue_note = f'{tag} {nonce} rpnote'
        db.session.flush()

        # Open reports go to the front of the queue: oldest first, so each is
        # dated a second before the oldest open report there already is.
        oldest = db.session.scalar(sa.select(sa.func.min(Report.timestamp))
                                   .where(Report.status == 'open'))
        cursor = min(oldest or now, now)

        def file_report(reporter, post, reason, note=None):
            nonlocal cursor
            report = reporter.report_post(post, reason, note)
            cursor -= timedelta(seconds=1)
            report.timestamp = cursor
            return report

        queue_report = file_report(queue_reporter, queue_post, 'spam',
                                   queue_note)
        dismiss_report = file_report(flagger, dismiss_post, 'harassment')
        hide_report = file_report(flagger, hide_post, 'other')
        forbid_report = file_report(flagger, forbid_post, 'spam')
        file_report(login_user, dup_post, 'spam')
        flagger.report_post(gone_post, 'spam', None).hide()
        login_user.follow(view_author)
        db.session.commit()
        hidden_own_body = ensure_hidden_own_post(login_user)
        return {
            'rp_view_username': view_author.username,
            'rp_view_post_id': view_post.id,
            'rp_view_body': view_post.body,
            'rp_word': word,
            'rp_gone_body': gone_post.body,
            'rp_own_post_id': own_post.id,
            'rp_own_body': own_post.body,
            'rp_own_hidden_body': hidden_own_body,
            'rp_poster_username': poster.username,
            'rp_send_post_id': send_post.id,
            'rp_nonote_post_id': nonote_post.id,
            'rp_dup_post_id': dup_post.id,
            'rp_q1_report_id': queue_report.id,
            'rp_q1_body': queue_post.body,
            'rp_q1_author': queue_author.username,
            'rp_q1_reporter': queue_reporter.username,
            'rp_q1_note': queue_note,
            'rp_q2_report_id': dismiss_report.id,
            'rp_q2_body': dismiss_post.body,
            'rp_q2_author': dismiss_author.username,
            'rp_q3_report_id': hide_report.id,
            'rp_q3_body': hide_post.body,
            'rp_q3_author': hide_author.username,
            'rp_q3_keep_body': keep_post.body,
            'rp_forbid_report_id': forbid_report.id,
        }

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
        db.session.commit()
        if Bookmark is not None:
            ensure_saved_pages(login_user)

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

        bookmarks = {}
        if Bookmark is not None:
            # Each post has its own author where a page must show exactly one
            # Save button (a profile, a search), and its own unique word. The
            # viewed post is dated a day ahead: Home shows it first because
            # the QA user follows its author, and so does Explore.
            ahead = now + timedelta(days=1)
            view_author = new_user('bmview')
            save_author = new_user('bmsave')
            unsave_author = new_user('bmunsave')
            list_author = new_user('bmlist')
            remove_author = new_user('bmremove')
            other_member = new_user('bmother')
            view_word = f'bmview{nonce}'
            save_word = f'bmsave{nonce}'
            view_post = new_dated_post(
                view_author, f'{tag} {nonce} {view_word}', ahead)
            save_post = new_post(save_author, save_word)
            unsave_post = new_post(unsave_author, f'bmunsave{nonce}')
            listed_post = new_post(list_author, f'bmlisted{nonce}')
            plain_post = new_post(list_author, f'bmplain{nonce}')
            other_only_post = new_post(list_author, f'bmotheronly{nonce}')
            remove_post = new_post(remove_author, f'bmremove{nonce}')
            message = Message(author=organizer, recipient=login_user,
                              body=f'{tag} {nonce} bmmessage{nonce}')
            db.session.add(message)
            db.session.flush()
            for post in (unsave_post, listed_post, remove_post):
                db.session.add(
                    Bookmark(user_id=login_user.id, post_id=post.id))
            for post in (listed_post, other_only_post):
                db.session.add(
                    Bookmark(user_id=other_member.id, post_id=post.id))
            login_user.follow(view_author)
            bookmarks = {
                'bm_view_username': view_author.username,
                'bm_view_post_id': view_post.id,
                'bm_view_word': view_word,
                'bm_save_username': save_author.username,
                'bm_save_post_id': save_post.id,
                'bm_save_word': save_word,
                'bm_save_body': save_post.body,
                'bm_unsave_username': unsave_author.username,
                'bm_unsave_post_id': unsave_post.id,
                'bm_unsave_body': unsave_post.body,
                'bm_listed_post_id': listed_post.id,
                'bm_listed_body': listed_post.body,
                'bm_plain_body': plain_post.body,
                'bm_remove_username': remove_author.username,
                'bm_remove_post_id': remove_post.id,
                'bm_remove_body': remove_post.body,
                'bm_other_id': other_member.id,
                'bm_other_username': other_member.username,
                'bm_other_only_body': other_only_post.body,
                'bm_message_id': message.id,
                'bm_message_body': message.body,
                'bm_page_newest_body': saved_page_body(1),
                'bm_page_oldest_body': saved_page_body(SAVED_PAGES_COUNT),
            }

        db.session.flush()
        login_user.follow(attendee)
        db.session.commit()

        reports = {}
        if Report is not None and hasattr(User, 'report_post'):
            reports = seed_reports(login_user, now)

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
        out.update(bookmarks)
        out.update(reports)
        sys.stdout.write(json.dumps(out) + '\n')


if __name__ == '__main__':
    main(sys.argv[1:])
