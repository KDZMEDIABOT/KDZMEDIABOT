"""Structured IRC chat context for LLM requests.

The context format follows docs/irc-thread-formatting-for-LLM-APIs-ru.md:
recent messages are rendered as one oldest-first transcript, and the current
user/message is appended below it so the whole block can be sent as a single
LLM user message.
"""

import json
import logging
import math
import os
import re
import threading
import time
from collections import deque
from datetime import datetime

logger = logging.getLogger(__name__)

CONTEXT_SCHEMA_VERSION = 2
DEFAULT_MAX_MESSAGES = 40
DEFAULT_MAX_MESSAGE_CHARS = 1000
MAX_NICK_CHARS = 64

AI_COMMAND_ALIASES = [
    '!ии', '!ИИ', '!иИ', '!Ии',
    '!ai', '!Ai', '!aI', '!AI',
]

# mIRC formatting/color codes are removed completely so they do not split words.
_IRC_FORMAT_CODES_RE = re.compile(
    r'\x03(?:\d{1,2}(?:,\d{1,2})?)?'
    r'|\x04(?:[0-9A-Fa-f]{6}(?:,[0-9A-Fa-f]{6})?)?'
    r'|[\x02\x0f\x16\x1d\x1f]'
)
# Remaining non-whitespace control characters are replaced with spaces.
_IRC_CONTROL_RE = re.compile(r'[\x00-\x08\x0b-\x1f\x7f]')
_WHITESPACE_RE = re.compile(r'\s+')
_PRIVMSG_RE = re.compile(
    r'^(?::(?P<source>\S+)\s+)?PRIVMSG\s+(?P<target>\S+)\s+:(?P<text>.*)$',
    re.DOTALL,
)


def clean_irc_text(value, max_chars=None):
    """Turn arbitrary IRC text into one safe, single-line transcript value."""
    if value is None:
        return ''
    raw = str(value)
    # CTCP (including ACTION) is not conversation text and is filtered out.
    if '\x01' in raw:
        return ''

    text = _IRC_FORMAT_CODES_RE.sub('', raw)
    text = _IRC_CONTROL_RE.sub(' ', text)
    text = _WHITESPACE_RE.sub(' ', text).strip()
    if max_chars is not None and len(text) > max_chars:
        if max_chars <= 1:
            return text[:max_chars]
        text = text[:max_chars - 1].rstrip() + '…'
    return text


def clean_nick(nick):
    return clean_irc_text(nick, max_chars=MAX_NICK_CHARS)


def format_timestamp(timestamp):
    """Format a stored epoch timestamp as HH:MM:SS in local time."""
    return datetime.fromtimestamp(float(timestamp)).strftime('%H:%M:%S')


def parse_privmsg_line(line):
    """Parse an IRC PRIVMSG line (incoming or outgoing).

    Returns (source_nick_or_None, target, text), or None when the line is not
    a PRIVMSG.
    """
    if not isinstance(line, str):
        return None
    match = _PRIVMSG_RE.match(line.rstrip('\r\n'))
    if not match:
        return None
    source = match.group('source')
    if source and '!' in source:
        source = source.split('!', 1)[0]
    return source, match.group('target'), match.group('text')


def parse_ai_command(message, aliases=None):
    """Return the query when message starts with an AI command alias.

    Returns None when the message is not an AI command. An alias without a
    query returns an empty string so callers can show the usage hint.
    """
    if not isinstance(message, str):
        return None
    stripped = message.strip()
    if not stripped:
        return None
    parts = stripped.split(None, 1)
    command = parts[0].casefold()
    accepted = {alias.casefold() for alias in (aliases or AI_COMMAND_ALIASES)}
    if command not in accepted:
        return None
    return parts[1].strip() if len(parts) > 1 else ''


def build_irc_context(messages, current_user, current_message,
                      max_messages=DEFAULT_MAX_MESSAGES,
                      max_message_chars=DEFAULT_MAX_MESSAGE_CHARS):
    """Render recent messages and the current query as one LLM context block."""
    entries = []
    for entry in messages or []:
        if not isinstance(entry, dict):
            continue
        nick = clean_nick(entry.get('nick'))
        text = clean_irc_text(entry.get('text'), max_chars=max_message_chars)
        if not nick or not text:
            continue
        timestamp = entry.get('timestamp')
        try:
            stamp = format_timestamp(timestamp)
        except (TypeError, ValueError, OverflowError, OSError):
            stamp = '--:--:--'
        entries.append(f'[{stamp}] <{nick}> {text}')

    if max_messages is not None and max_messages > 0:
        entries = entries[-max_messages:]
    elif max_messages == 0:
        entries = []

    lines = ['Recent IRC conversation (oldest first):']
    if entries:
        lines.append('')
        lines.extend(entries)

    user = clean_nick(current_user)
    query = clean_irc_text(current_message, max_chars=max_message_chars)
    lines.extend([
        '',
        f'Current user: {user}',
        f'Current message: {query}',
    ])
    return '\n'.join(lines)


class IrcContextBuffer:
    """Thread-safe per-channel IRC message history shared with LLM requests."""

    def __init__(self, max_messages=DEFAULT_MAX_MESSAGES,
                 max_message_chars=DEFAULT_MAX_MESSAGE_CHARS,
                 storage_path=None, clock=None):
        self._max_messages = max(1, int(max_messages))
        self._max_message_chars = max(1, int(max_message_chars))
        self._storage_path = storage_path
        self._clock = clock or time.time
        self._lock = threading.RLock()
        self._channels = {}
        self._load()

    @staticmethod
    def _channel_key(channel):
        if channel is None:
            return ''
        return str(channel).strip().casefold()

    def _load(self):
        path = self._storage_path
        if not path or not os.path.exists(path):
            return
        try:
            with open(path, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except (OSError, ValueError) as exc:
            logger.warning('Could not load IRC context from %s: %s', path, exc)
            return

        # Legacy versions stored a flat list of unlabelled strings without
        # timestamps, so they cannot be converted reliably and are ignored.
        if not isinstance(data, dict) or data.get('version') != CONTEXT_SCHEMA_VERSION:
            return
        channels = data.get('channels')
        if not isinstance(channels, dict):
            return

        loaded = {}
        for channel, records in channels.items():
            key = self._channel_key(channel)
            if not key or not isinstance(records, list):
                continue
            history = deque(maxlen=self._max_messages)
            for record in records:
                if not isinstance(record, dict):
                    continue
                timestamp = record.get('timestamp')
                if (isinstance(timestamp, bool)
                        or not isinstance(timestamp, (int, float))
                        or not math.isfinite(timestamp)):
                    continue
                nick = clean_nick(record.get('nick'))
                text = clean_irc_text(record.get('text'),
                                      max_chars=self._max_message_chars)
                if not nick or not text:
                    continue
                history.append({
                    'timestamp': float(timestamp),
                    'nick': nick,
                    'text': text,
                })
            if history:
                loaded[key] = history
        with self._lock:
            self._channels = loaded

    def _save_locked(self):
        path = self._storage_path
        if not path:
            return
        payload = {
            'version': CONTEXT_SCHEMA_VERSION,
            'channels': {
                channel: list(history)
                for channel, history in self._channels.items()
                if history
            },
        }
        tmp_path = f'{path}.tmp.{os.getpid()}.{threading.get_ident()}'
        try:
            with open(tmp_path, 'w', encoding='utf-8') as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, path)
        except OSError as exc:
            logger.warning('Could not save IRC context to %s: %s', path, exc)
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass

    def add_message(self, channel, nick, text, timestamp=None):
        """Normalize and append a message. Returns False if it is filtered."""
        key = self._channel_key(channel)
        clean_n = clean_nick(nick)
        clean_t = clean_irc_text(text, max_chars=self._max_message_chars)
        if not key or not clean_n or not clean_t:
            return False

        if timestamp is None:
            timestamp = self._clock()
        if isinstance(timestamp, bool):
            return False
        try:
            stamp = float(timestamp)
        except (TypeError, ValueError):
            return False
        if not math.isfinite(stamp):
            return False

        with self._lock:
            history = self._channels.get(key)
            if history is None:
                history = deque(maxlen=self._max_messages)
                self._channels[key] = history
            history.append({
                'timestamp': stamp,
                'nick': clean_n,
                'text': clean_t,
            })
            self._save_locked()
        return True

    def snapshot(self, channel):
        key = self._channel_key(channel)
        with self._lock:
            history = self._channels.get(key)
            if not history:
                return []
            return [dict(entry) for entry in history]

    def render_context(self, channel, current_user, current_message):
        return build_irc_context(
            self.snapshot(channel),
            current_user=current_user,
            current_message=current_message,
            max_messages=self._max_messages,
            max_message_chars=self._max_message_chars,
        )
