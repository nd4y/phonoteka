"""Use a real FLAC and native Music journal for a bounded seed title correction."""
import hashlib
import json
import os
import subprocess
from uuid import uuid4

from mutagen.flac import FLAC, Picture
import pytest

from phonoteka import media, music_seed_title, music_sync, source_title_restore


def save_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')


class SeedFixture:
    def __init__(self, root):
        music = root / 'Music'
        self.ready = root / 'Ready'
        self.state = root / 'state'
        for folder in (music, self.ready, self.state):
            folder.mkdir()
        self.name = 'Review/01 - Original song.flac'
        self.target = music / self.name
        self.target.parent.mkdir()
        self.track_id = str(uuid4())
        self.job_id = str(uuid4())
        self.operation_id = uuid4().hex
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'sine=frequency=440:duration=0.1',
                        '-y', str(self.target)], check=True, capture_output=True, timeout=25)
        audio = FLAC(self.target)
        audio['title'] = ['original song']
        audio['artist'] = ['Fixture performer']
        audio['lyrics'] = ['[00:00.00]Test lyric']
        picture = Picture()
        picture.type = 3
        picture.mime = 'image/png'
        picture.data = b'embedded test bytes'
        audio.add_picture(picture)
        audio.save()
        self.before = media.sha256_file(self.target)
        self.protected_sha256 = source_title_restore.protected_sha256(self.target)
        self.audio_identity = media.audio_identity(self.target)
        self.work = root / 'work.flac'
        self.work.write_bytes(self.target.read_bytes())
        audio = FLAC(self.work)
        audio['title'] = ['Original Song']
        audio.save()
        self.work_sha = media.sha256_file(self.work)
        info = music.stat()
        self.config = {'music': str(music), 'ready': str(self.ready), 'music_identity': [info.st_dev, info.st_ino]}
        self.initial = root / 'initial.json'
        self.request = root / 'request.json'
        initial = {'schema': 1, 'music_identity': self.config['music_identity'], 'seed_snapshot_sha256': 'a' * 64,
                   'tracks': {self.track_id: {'path': self.name, 'sha256': self.before}}, 'pending': None,
                   'delivered_count': 0, 'conflicts': {}}
        save_json(self.initial, initial)
        save_json(self.state / 'state.json', {**initial, 'queue': {}, 'seen_jobs': []})
        save_json(self.request, {'contract': music_seed_title.CONTRACT,
                                 'initial_ledger_sha256': hashlib.sha256(self.initial.read_bytes()).hexdigest(),
                                 'items': [{'track_id': self.track_id, 'job_id': self.job_id, 'work_sha256': self.work_sha,
                                            'path': self.name, 'seed_sha256': self.before}]})
        self.job_state = 'succeeded'
        self.receipt = {'contract': music_seed_title.RECEIPT, 'source_sha256': 'b' * 64,
                        'before_sha256': self.before, 'after_sha256': self.work_sha,
                        'protected_sha256': self.protected_sha256, 'audio_identity': self.audio_identity}

    def delivery(self):
        instance = music_sync.Delivery(self.config, self.state, None)
        instance.catalogue = self
        return instance

    def job(self, job_id, *, fresh=False):
        assert fresh and job_id == self.job_id
        return {'kind': 'apply', 'id': self.job_id, 'state': self.job_state,
                'results': [{'track_id': self.track_id, 'item_state': 'succeeded', 'operation_id': self.operation_id,
                             'sha256': self.work_sha, 'source_title_restore': self.receipt}]}

    def get(self, path):
        assert path == '/api/tracks/' + self.track_id
        return {'id': self.track_id, 'sha256': self.work_sha, 'format': 'flac', 'relative_path': 'work.flac',
                'possible_mix': True, 'recording_classification': {'origin': 'segment_conflict',
                    'kind': 'possible_mix', 'input_sha256': self.work_sha}, 'tag_values': {'title': ['Original Song']}}

    def restore(self, delivery=None):
        return music_seed_title.restore(delivery or self.delivery(), self.request, self.initial)


@pytest.fixture
def seed(tmp_path):
    return SeedFixture(tmp_path)


def test_seed_title_restores_only_title_at_existing_path_and_retains_backup(seed):
    alias = seed.target.with_name('retained inode')
    os.link(seed.target, alias)
    assert seed.restore() == {'operation': music_seed_title.CONTRACT, 'requested': 1, 'restored': 1,
                             'already_restored': 0}
    target = FLAC(seed.target)
    assert target['title'] == ['Original Song'] and target['lyrics'] == ['[00:00.00]Test lyric']
    assert target.pictures[0].data == b'embedded test bytes'
    assert source_title_restore.protected_sha256(seed.target) == seed.protected_sha256
    assert media.audio_identity(seed.target) == seed.audio_identity
    delivery = seed.delivery()
    record = delivery.state['tracks'][seed.track_id]
    assert record['effect'] == music_seed_title.CONTRACT and record['path'] == seed.name
    assert record['sha256'] == media.sha256_file(seed.target)
    assert music_sync.stable_hash(delivery.stage / record['backup'])[0] == seed.before
    assert music_sync.stable_hash(alias)[0] == seed.before
    assert not list(seed.ready.iterdir())
    assert seed.restore()['already_restored'] == 1


@pytest.mark.parametrize('mismatch', ['unsettled', 'protected', 'target', 'seed', 'ready'])
def test_seed_title_fails_closed_on_inconsistent_proof(seed, mismatch):
    if mismatch == 'unsettled':
        seed.job_state = 'running'
    elif mismatch == 'protected':
        seed.receipt['protected_sha256'] = 'c' * 64
    elif mismatch == 'target':
        seed.target.write_bytes(b'foreign concurrent writer')
    elif mismatch == 'seed':
        seed.initial.write_bytes(seed.initial.read_bytes() + b' ')
    else:
        (seed.ready / 'work.flac').write_bytes(seed.target.read_bytes())
    actual = seed.target.read_bytes()
    with pytest.raises(music_sync.Deferred):
        seed.restore()
    assert seed.target.read_bytes() == actual
    assert seed.delivery().state['delivered_count'] == 0


def test_seed_title_reconciles_exchange_before_receipt_after_restart(seed, monkeypatch):
    delivery = seed.delivery()

    def interrupted(_pending):
        raise RuntimeError('interrupted after durable exchange')

    monkeypatch.setattr(delivery, 'finish', interrupted)
    with pytest.raises(RuntimeError, match='after durable exchange'):
        seed.restore(delivery)
    assert FLAC(seed.target)['title'] == ['Original Song']
    assert seed.delivery().state['pending']['effect'] == music_seed_title.CONTRACT
    assert seed.restore()['already_restored'] == 1
    assert seed.delivery().state['delivered_count'] == 1
    assert len(list((seed.state / 'receipts').iterdir())) == 1
