import sqlalchemy.orm as so
from flask import request
from app.models import Post
from app.api import bp
from app.api.auth import token_auth
from app.api.errors import bad_request
from app.post_search import SearchError, parse_search_args, search_query


@bp.route('/posts/search', methods=['GET'])
@token_auth.login_required
def search_posts():
    try:
        criteria = parse_search_args(request.args)
    except SearchError as e:
        return bad_request(e.message)
    per_page = min(request.args.get('per_page', 10, type=int), 100)
    query = search_query(criteria, token_auth.current_user()).options(
        so.joinedload(Post.author))
    # Only the filters that were given travel into the next/prev/self links.
    filters = {'q': criteria.q}
    if criteria.author:
        filters['author'] = criteria.author
    if criteria.date_from:
        filters['from'] = criteria.date_from.isoformat()
    if criteria.date_to:
        filters['to'] = criteria.date_to.isoformat()
    if criteria.followed:
        filters['followed'] = 1
    return Post.to_collection_dict(query, criteria.page, per_page,
                                   'api.search_posts', **filters)
