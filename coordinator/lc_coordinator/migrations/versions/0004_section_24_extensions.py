"""section 24 extensions

Revision ID: 0004
Revises: 0003
Create Date: 2026-10-11 19:18:48.585252
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = '0004'
down_revision = '0003'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table('app_settings',
    sa.Column('key', sa.String(length=96), nullable=False),
    sa.Column('value', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.PrimaryKeyConstraint('key')
    )
    op.create_table('coordinator_nodes',
    sa.Column('node_id', sa.String(length=96), nullable=False),
    sa.Column('url', sa.String(length=255), nullable=True),
    sa.Column('version', sa.String(length=32), nullable=True),
    sa.Column('started_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('last_seen', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('is_leader', sa.Boolean(), nullable=False),
    sa.Column('leader_since', sa.DateTime(timezone=True), nullable=True),
    sa.PrimaryKeyConstraint('node_id')
    )
    op.create_table('notification_channels',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('name', sa.String(length=64), nullable=False),
    sa.Column('kind', sa.String(length=16), nullable=False),
    sa.Column('config', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('min_level', sa.String(length=8), nullable=False),
    sa.Column('ops', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('enabled', sa.Boolean(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("kind IN ('email','telegram','webhook')", name='ck_channels_kind'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('name')
    )
    op.create_table('trace_spans',
    sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
    sa.Column('trace_id', sa.String(length=32), nullable=False),
    sa.Column('span_id', sa.String(length=16), nullable=False),
    sa.Column('parent_id', sa.String(length=16), nullable=True),
    sa.Column('name', sa.String(length=96), nullable=False),
    sa.Column('service', sa.String(length=64), nullable=False),
    sa.Column('worker_id', sa.UUID(), nullable=True),
    sa.Column('job_id', sa.Integer(), nullable=True),
    sa.Column('chunk_id', sa.Integer(), nullable=True),
    sa.Column('started_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('duration_ms', sa.Float(), nullable=True),
    sa.Column('status', sa.String(length=16), nullable=False),
    sa.Column('attrs', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('trace_id', 'span_id', name='uq_spans_trace_span')
    )
    op.create_index('ix_spans_chunk', 'trace_spans', ['chunk_id'], unique=False)
    op.create_index('ix_spans_started', 'trace_spans', ['started_at'], unique=False)
    op.create_index('ix_spans_trace', 'trace_spans', ['trace_id'], unique=False)
    op.create_table('notifications',
    sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
    sa.Column('channel_id', sa.Integer(), nullable=False),
    sa.Column('event_id', sa.BigInteger(), nullable=True),
    sa.Column('subject', sa.String(length=200), nullable=False),
    sa.Column('body', sa.Text(), nullable=False),
    sa.Column('level', sa.String(length=8), nullable=False),
    sa.Column('status', sa.String(length=12), nullable=False),
    sa.Column('attempts', sa.Integer(), nullable=False),
    sa.Column('last_error', sa.String(length=200), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('next_try_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('sent_at', sa.DateTime(timezone=True), nullable=True),
    sa.ForeignKeyConstraint(['channel_id'], ['notification_channels.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('channel_id', 'event_id', name='uq_notifications_channel_event')
    )
    op.create_index('ix_notifications_status', 'notifications', ['status', 'next_try_at'], unique=False)
    op.create_table('user_quotas',
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('max_active_jobs', sa.Integer(), nullable=True),
    sa.Column('max_running_jobs', sa.Integer(), nullable=True),
    sa.Column('max_ids_per_job', sa.BigInteger(), nullable=True),
    sa.Column('max_servers_per_job', sa.Integer(), nullable=True),
    sa.Column('max_total_bytes', sa.BigInteger(), nullable=True),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('user_id')
    )
    op.add_column('files', sa.Column('dedup_of', sa.BigInteger(), nullable=True))
    op.add_column('files', sa.Column('replica_uri', sa.Text(), nullable=True))
    op.add_column('files', sa.Column('replica_etag', sa.String(length=80), nullable=True))
    op.add_column('files', sa.Column('replicated_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('files', sa.Column('replica_error', sa.String(length=128), nullable=True))
    op.create_index('ix_files_checksum', 'files', ['checksum', 'size'], unique=False)
    op.create_foreign_key('fk_files_dedup_of', 'files', 'files', ['dedup_of'], ['id'], ondelete='SET NULL')
    op.add_column('job_workers', sa.Column('standby', sa.Boolean(), server_default=sa.false(), nullable=False))
    op.add_column('job_workers', sa.Column('download_threads', sa.Integer(), nullable=True))
    op.add_column('job_workers', sa.Column('bandwidth_bps', sa.Float(), nullable=True))
    op.add_column('range_chunks', sa.Column('trace_id', sa.String(length=32), nullable=True))
    op.add_column('workers', sa.Column('build_id', sa.String(length=32), nullable=True))


def downgrade() -> None:
    op.drop_column('workers', 'build_id')
    op.drop_column('range_chunks', 'trace_id')
    op.drop_column('job_workers', 'bandwidth_bps')
    op.drop_column('job_workers', 'download_threads')
    op.drop_column('job_workers', 'standby')
    op.drop_constraint('fk_files_dedup_of', 'files', type_='foreignkey')
    op.drop_index('ix_files_checksum', table_name='files')
    op.drop_column('files', 'replica_error')
    op.drop_column('files', 'replicated_at')
    op.drop_column('files', 'replica_etag')
    op.drop_column('files', 'replica_uri')
    op.drop_column('files', 'dedup_of')
    op.drop_table('user_quotas')
    op.drop_index('ix_notifications_status', table_name='notifications')
    op.drop_table('notifications')
    op.drop_index('ix_spans_trace', table_name='trace_spans')
    op.drop_index('ix_spans_started', table_name='trace_spans')
    op.drop_index('ix_spans_chunk', table_name='trace_spans')
    op.drop_table('trace_spans')
    op.drop_table('notification_channels')
    op.drop_table('coordinator_nodes')
    op.drop_table('app_settings')
