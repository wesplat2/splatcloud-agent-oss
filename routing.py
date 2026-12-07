"""Department policy for Discord command invocations."""

import shlex
from dataclasses import dataclass

from access import NC_COMMANDS
from ideas import STATUSES
from services import channel_id

HQ = 'headquarters'
ADMIN = 'administration'
UPLOADS = 'uploads'
IDEAS = 'ideas'
BRIEFING = 'briefing'
ANNOUNCEMENTS = 'announcements'
ANY_COMMAND_CHANNEL = '*'

CHANNEL_SETTINGS = {
    HQ: 'HEADQUARTERS_CHANNEL_ID',
    ADMIN: 'ADMINISTRATION_CHANNEL_ID',
    UPLOADS: 'UPLOAD_CHANNEL_ID',
    IDEAS: 'IDEAS_CHANNEL_ID',
    BRIEFING: 'BRIEFING_CHANNEL_ID',
    ANNOUNCEMENTS: 'ANNOUNCEMENTS_CHANNEL_ID',
}
REPLY_PERMISSIONS = ('view_channel', 'send_messages', 'read_message_history')
REQUIRED_PERMISSIONS = {
    HQ: (*REPLY_PERMISSIONS, 'manage_messages'),
    ADMIN: ('view_channel', 'manage_messages'),
    UPLOADS: (*REPLY_PERMISSIONS, 'embed_links', 'manage_messages'),
    IDEAS: ('view_channel', 'manage_messages'),
    BRIEFING: (*REPLY_PERMISSIONS, 'embed_links', 'manage_messages'),
    ANNOUNCEMENTS: ('view_channel', 'send_messages', 'embed_links'),
}


def department_channels(env):
    channels = {department: channel_id(env, setting) for department, setting in CHANNEL_SETTINGS.items()}
    if missing := [CHANNEL_SETTINGS[key] for key, value in channels.items() if value is None]:
        raise ValueError('Departmental routing requires ' + ', '.join(missing) + '.')
    if len(set(channels.values())) != len(channels):
        raise ValueError('Departmental channel IDs must be distinct.')
    return channels


@dataclass(frozen=True)
class Route:
    department: str
    permission: str = ''


ROUTES = {
    '!help': Route(ANY_COMMAND_CHANNEL),
    '!whoami': Route(ANY_COMMAND_CHANNEL),
    '!ai': Route(HQ, 'ai'),
    '!search': Route(HQ, 'nc_search'),
    '!download': Route(HQ, 'nc_download'),
    '!services': Route(HQ, 'services'),
    '!uptime': Route(HQ, 'services'),
    '!quota': Route(ADMIN, 'nc_quota'),
    '!health': Route(ADMIN, 'health'),
    '!status': Route(ADMIN, 'status'),
    '!stats': Route(ADMIN, 'manage_service'),
    '!users': Route(ADMIN, 'manage_users'),
    '!shares': Route(ADMIN, 'confirm_shares'),
    '!reset': Route(ADMIN, 'reset'),
    '!upload': Route(UPLOADS, 'upload'),
    '!myuploads': Route(UPLOADS, 'upload_history'),
    '!recent': Route(UPLOADS, 'upload_history'),
    '!uploadinfo': Route(UPLOADS, 'upload_history'),
}
USER_ACTIONS = frozenset({'add', 'remove', 'info', 'grant', 'revoke', 'allowpath', 'denypath', 'uploadpath', 'geminirpm'})
NC_ROUTES = {
    action: Route(ADMIN if action == 'quota' else HQ, NC_COMMANDS[action])
    for action in ('ls', 'find', 'stat', 'link', 'share', 'quota')
}
COMMANDS = ROUTES.keys() | {'!nc', '!user', '!maintenance', '!changelog', '!ideas', '!idea', '!briefing', '!feedback'}


def shell_action(argument):
    try:
        return next(iter(shlex.split(argument)), '')
    except ValueError:
        # Malformed arguments can still receive syntax guidance for a known action.
        return argument.split(maxsplit=1)[0] if argument else ''


def idea_action(argument, owner):
    action, _, value = argument.partition(' ')
    reference, _, _ = value.strip().partition(' ')
    if action in ('view', 'status'):
        return 'idea_view'
    if action in ('set', 'delete') or action in STATUSES and (
        owner or reference.isdecimal() or action in ('approve', 'reject', 'complete')
    ):
        return 'manage_ideas'
    return 'idea_submit'


def route_for(command, argument, owner):
    if command == '!nc':
        return NC_ROUTES.get(shell_action(argument).lower()) if argument else Route(HQ)
    if command == '!user':
        return Route(ADMIN, 'manage_users') if shell_action(argument) in USER_ACTIONS or not argument else None
    if command == '!maintenance':
        return Route(ADMIN, 'manage_service') if shell_action(argument) in ('', 'start', 'status', 'end') else None
    if command == '!changelog':
        action = shell_action(argument)
        if action == 'publish':
            return Route(ADMIN, 'manage_service')
        return Route(HQ, 'services') if not argument or action.isdecimal() else None
    if command == '!ideas':
        if argument.partition(' ')[0] == 'all':
            return Route(IDEAS, 'manage_ideas')
        return Route(IDEAS, 'idea_view') if not argument or argument.isdecimal() else None
    if command == '!idea':
        return Route(IDEAS, idea_action(argument, owner))
    if command == '!briefing':
        return Route(BRIEFING, 'briefing_archive' if argument else 'briefing')
    if command == '!feedback':
        if argument.partition(' ')[0] == 'inbox':
            return Route(ADMIN, 'manage_service')
        return Route(HQ, 'feedback')
    return ROUTES.get(command)
