import sqlalchemy.orm as so
from flask import request, abort
from app import db
from app.models import Post
from app.api import bp
from app.api.auth import token_auth


def bookmarks_page(user, endpoint, **kwargs):
    page = request.args.get('page', 1, type=int)
    per_page = min(request.args.get('per_page', 10, type=int), 100)
    query = user.bookmarked_posts_select().options(so.joinedload(Post.author))
    return Post.to_collection_dict(query, page, per_page, endpoint, **kwargs)


@bp.route('/bookmarks', methods=['GET'])
@token_auth.login_required
def get_bookmarks():
    return bookmarks_page(token_auth.current_user(), 'api.get_bookmarks')


@bp.route('/users/<int:id>/bookmarks', methods=['GET'])
@token_auth.login_required
def get_user_bookmarks(id):
    user = token_auth.current_user()
    if user.id != id:
        abort(403)
    return bookmarks_page(user, 'api.get_user_bookmarks', id=id)


@bp.route('/posts/<int:id>/bookmark', methods=['POST'])
@token_auth.login_required
def bookmark_post(id):
    post = db.get_or_404(Post, id)
    token_auth.current_user().bookmark(post)
    return '', 204


@bp.route('/posts/<int:id>/bookmark', methods=['DELETE'])
@token_auth.login_required
def unbookmark_post(id):
    post = db.get_or_404(Post, id)
    token_auth.current_user().unbookmark(post)
    return '', 204
