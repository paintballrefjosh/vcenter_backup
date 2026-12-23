"""What the Backups page relies on: honest health, and no duplicate members."""
from datetime import datetime, timedelta

from app.models.backup import BackupGroup, BackupJob, JobStatus, JobType, VMBackupAssignment
from app.models.vcenter import VCenterServer
from tests.test_security import c  # noqa: F401


async def seed(c):  # noqa: F811
    async with c.sessions() as db:
        db.add_all([VCenterServer(id=1, name='vc', host='h', username='u', password='x'),
                    BackupGroup(id=1, name='a'), BackupGroup(id=2, name='b'),
                    VMBackupAssignment(id=1, vm_id='x', vm_name='x', vcenter_id=1, group_id=1),
                    VMBackupAssignment(id=2, vm_id='x', vm_name='x', vcenter_id=1, group_id=2)])
        await db.commit()


async def test_vm_cannot_be_in_a_group_twice(c):  # noqa: F811
    await seed(c)
    h = await c.headers('boss')
    body = {'vm_id': 'x', 'vm_name': 'x', 'vcenter_id': 1, 'group_id': 1}
    assert (await c.http.post('/api/backups/assignments', headers=h, json=body)).status_code == 409
    assert (await c.http.put('/api/backups/assignments/2', headers=h, json={'group_id': 1})).status_code == 409
    assert (await c.http.put('/api/backups/assignments/2', headers=h, json={'group_id': 2})).status_code == 200
    body['vm_id'] = 'y'
    assert (await c.http.post('/api/backups/assignments', headers=h, json=body)).status_code == 201


async def test_health_ignores_unverified_backups_and_reports_the_latest_job(c):  # noqa: F811
    await seed(c)
    h = await c.headers('viewer')
    now = datetime.utcnow()

    async def add(**kw):
        async with c.sessions() as db:
            db.add(BackupJob(vm_name='x', vm_id='x', vcenter_id=1, group_id=1, **kw))
            await db.commit()

    async def health():
        rows = (await c.http.get('/api/dashboard/vm-health', headers=h)).json()
        return {r['assignment_id']: r for r in rows}
    done = dict(status=JobStatus.success, end_time=now - timedelta(hours=1))
    await add(type=JobType.full, verified=False, **done)
    assert (await health())[1]['is_overdue'] and (await health())[1]['last_backup_time'] is None
    await add(type=JobType.full, verified=True, size_bytes=5, **done)
    row = (await health())[1]
    assert not row['is_overdue'] and row['last_backup_bytes'] == 5
    await add(type=JobType.incremental, status=JobStatus.failed, error_message='boom')
    await add(type=JobType.restore, status=JobStatus.running)
    rows = await health()
    assert rows[1]['latest_job']['status'] == 'failed' and rows[1]['latest_job']['error_message'] == 'boom'
    assert rows[2]['latest_job'] is None


async def test_jobs_queued_together_have_a_fixed_order(c):  # noqa: F811
    await seed(c)
    async with c.sessions() as db:
        now = datetime.utcnow()
        db.add_all(BackupJob(id=i, vm_name='x', vm_id='x', status=JobStatus.success, type=JobType.full, created_at=now)
                   for i in (13, 11, 15, 12, 14))
        await db.commit()
    h, ids = await c.headers('viewer'), []
    for offset in (0, 2, 4):
        r = await c.http.get(f'/api/backups/jobs?limit=2&offset={offset}', headers=h)
        ids += [j['id'] for j in r.json()]
    assert ids[:5] == [15, 14, 13, 12, 11]
