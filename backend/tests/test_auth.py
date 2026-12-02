import hashlib
import hmac
import json
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient
from app.auth import verify_init_data
from app.main import app

TOKEN = 'test-token-not-a-real-bot'
NOW = 1_800_000_000


def signed(**extra):
    data = {'auth_date': str(NOW), 'user': json.dumps({'id': 123456})} | extra
    check = '\n'.join(f'{k}={v}' for k, v in sorted(data.items()))
    key = hmac.new(b'WebAppData', TOKEN.encode(), hashlib.sha256).digest()
    data['hash'] = hmac.new(key, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(data)


def test_valid_and_additional_signed_fields():
    assert verify_init_data(signed(signature='signed-future-field'), TOKEN, now=NOW) == 123456


@pytest.mark.parametrize('raw', [signed() + '&user=x', signed().replace('123456', '999999'), 'hash=bad', signed(user='{}'), signed(user='{"id":true}')])
def test_invalid_auth(raw):
    with pytest.raises(ValueError):
        verify_init_data(raw, TOKEN, now=NOW)


@pytest.mark.parametrize('clock', [NOW + 3601, NOW - 31])
def test_expired_or_future(clock):
    with pytest.raises(ValueError):
        verify_init_data(signed(), TOKEN, now=clock)


def test_wrong_bot():
    with pytest.raises(ValueError):
        verify_init_data(signed(), 'another-token', now=NOW)


def test_missing_auth_never_connects_database(monkeypatch):
    monkeypatch.setenv('BOT_TOKEN', TOKEN)
    monkeypatch.setenv('DATABASE_URL', 'not-a-real-dsn')
    def forbidden(*args, **kwargs):
        raise AssertionError('Database must not be called for invalid auth')
    monkeypatch.setattr('app.main.psycopg.connect', forbidden)
    client = TestClient(app)
    assert client.get('/api/cabinet').status_code == 401
    assert client.get('/api/cabinet', headers={'Authorization': 'tma hash=bad'}).status_code == 401
    assert client.get('/api/health').json() == {'status': 'ok'}
    assert client.get('/api/config').headers['cache-control'] == 'no-store'


def test_demo_is_explicit_and_never_authenticates(monkeypatch):
    monkeypatch.delenv('DEMO_MODE', raising=False)
    monkeypatch.delenv('BOT_TOKEN', raising=False)
    client = TestClient(app)
    assert client.get('/api/config').json() == {'demo_available': False}
    monkeypatch.setenv('DEMO_MODE', 'true')
    assert client.get('/api/config').json() == {'demo_available': True}
    assert client.get('/api/cabinet').status_code == 503


def test_all_data_queries_are_scoped_to_authenticated_designer(monkeypatch):
    from contextlib import nullcontext
    queries = []
    class Result:
        def __init__(self, one=None, many=None):
            self.one, self.many = one, many or []
        def fetchone(self):
            return self.one
        def fetchall(self):
            return self.many
    class Connection:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def transaction(self): return nullcontext()
        def execute(self, query, params=None):
            queries.append((query, params))
            if 'WHERE telegram_id' in query:
                assert params == (123456,)
                return Result({'designer_id': 'OWN', 'full_name': 'Test', 'level_code': 'bronze', 'loyalty_weight': 320})
            if 'SELECT rub_per_lr' in query:
                assert params is None  # Global program rate; contains no designer data.
                return Result({'rub_per_lr': 0.2})
            if 'get_settlement_balance' in query:
                assert params == (123456,)
                return Result({'commission_rub': 6000, 'bonus_lr': 11000,
                  'commission_accrued_rub': 10000, 'commission_paid_rub': 4000,
                  'bonus_accrued_lr': 21000, 'bonus_redeemed_lr': 10000})
            if query.startswith('SELECT'):
                assert params == ('OWN',)
                if 'AS remaining' in query:
                    return Result({'remaining': 1000})
                if 'SUM(amount)' in query:
                    return Result({'commission_rub': 0, 'bonus_lr': 0})
                if 'AS delivered' in query:
                    return Result({'active': 35, 'delivered': 12, 'total': 47})
                if 'COUNT(*)' in query:
                    return Result({'count': 0})
                return Result(many=[])
            return Result()
    monkeypatch.setenv('BOT_TOKEN', TOKEN)
    monkeypatch.setenv('DATABASE_URL', 'unused')
    monkeypatch.setattr('app.main.verify_init_data', lambda raw, token: 123456)
    monkeypatch.setattr('app.main.psycopg.connect', lambda *args, **kwargs: Connection())
    response = TestClient(app).get('/api/cabinet?designer_id=OTHER', headers={'Authorization': 'tma signed'})
    assert response.status_code == 200
    assert response.json()['designer']['designer_id'] == 'OWN'
    balance = response.json()['balance']
    assert balance['bonus_lr'] == 11000
    assert balance['bonus_accrued_lr'] == balance['bonus_lr'] + balance['bonus_redeemed_lr']
    assert balance['commission_accrued_rub'] == balance['commission_rub'] + balance['commission_paid_rub']
    assert any('e.settled_at' in q and p == ('OWN',) for q, p in queries)
    assert len([q for q, p in queries if q.startswith('SELECT')]) == 8
    assert response.json()['project_summary']['total'] == 47
    assert response.json()['projects'] == []
    assert response.json()['rub_per_lr'] == 0.2
    assert response.json()['loyalty']['weight'] == 320
    assert response.json()['loyalty']['next_threshold'] == 500
    assert 'total_amount_rub' not in response.json()['project_summary']
    assert response.json()['category_totals'] == []


