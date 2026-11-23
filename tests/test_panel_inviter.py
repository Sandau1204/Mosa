import asyncio
import datetime
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import discord

from webserver import app


class PanelInviterTests(unittest.TestCase):
    def setUp(self):
        self.client = app.test_client()
        with self.client.session_transaction() as session:
            session['user'] = {'id': '42'}

    def get_members(self, bot):
        with patch.dict(os.environ, {'OWNER_ID': '42'}), \
                patch('webserver.bot_instance', bot), \
                patch('webserver.run_coro', side_effect=asyncio.run):
            return self.client.get('/api/servers/123/members')

    def test_inviter_is_included_when_outside_first_hundred_members(self):
        joined_at = datetime.datetime.now(datetime.timezone.utc)
        inviter = SimpleNamespace(
            id=999,
            display_name='Inviter',
            display_avatar=SimpleNamespace(url='https://example.test/avatar.png'),
            top_role=SimpleNamespace(name='Member'),
            bot=False,
            joined_at=joined_at,
        )
        members = [
            SimpleNamespace(
                id=member_id,
                display_name=f'Member {member_id}',
                display_avatar=SimpleNamespace(url='https://example.test/avatar.png'),
                top_role=SimpleNamespace(name='Member'),
                bot=False,
                joined_at=joined_at,
            )
            for member_id in range(100)
        ]
        target = SimpleNamespace(id=456)
        entry = SimpleNamespace(target=target, user=inviter, created_at=joined_at)

        async def audit_logs(**kwargs):
            yield entry

        guild = SimpleNamespace(
            id=123,
            me=SimpleNamespace(joined_at=joined_at),
            members=members + [inviter],
            get_member=lambda member_id: inviter if member_id == inviter.id else None,
            audit_logs=audit_logs,
        )
        bot = SimpleNamespace(
            get_guild=lambda guild_id: guild,
            user=SimpleNamespace(id=456),
        )

        response = self.get_members(bot)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json['members']), 100)
        self.assertEqual(response.json['members'][0]['id'], '999')
        self.assertTrue(response.json['members'][0]['invited_bot'])
        self.assertIsNone(response.json['inviter_error'])

    def test_missing_audit_log_permission_is_reported_to_panel(self):
        joined_at = datetime.datetime.now(datetime.timezone.utc)
        forbidden = discord.Forbidden(
            response=SimpleNamespace(status=403, reason='Forbidden'),
            message='Missing Permissions',
        )

        async def audit_logs(**kwargs):
            raise forbidden
            yield

        guild = SimpleNamespace(
            id=123,
            me=SimpleNamespace(joined_at=joined_at),
            members=[],
            audit_logs=audit_logs,
        )
        bot = SimpleNamespace(
            get_guild=lambda guild_id: guild,
            user=SimpleNamespace(id=456),
        )

        response = self.get_members(bot)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json['inviter_error'], 'missing_view_audit_log')
