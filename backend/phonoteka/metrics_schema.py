"""Track the committed inputs of the expensive monitoring aggregates."""
SOURCES = {
    'jobs': 'kind,state,stage,total,completed,failed,created_at',
    'job_status': 'public_payload',
    'job_items': 'job_id,state',
    'track_status': None,
    'analysis_status': None,
    'settings': 'key,value',
}


def install(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS metrics_snapshot_version(
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1), version INTEGER NOT NULL)""")
    conn.execute('INSERT OR IGNORE INTO metrics_snapshot_version VALUES(1,0)')
    for table, columns in SOURCES.items():
        for operation in ('INSERT', 'UPDATE', 'DELETE'):
            event = operation + (' OF ' + columns if operation == 'UPDATE' and columns else '')
            conditions = []
            if table == 'settings':
                names = {'UPDATE': ('OLD', 'NEW'), 'INSERT': ('NEW',), 'DELETE': ('OLD',)}[operation]
                conditions.append('(' + ' OR '.join(
                    f"({name}.key LIKE 'recognition_usage:%' OR {name}.key LIKE 'provider_breaker:%')" for name in names) + ')')
            if operation == 'UPDATE' and columns:
                conditions.append('(' + ' OR '.join(f'OLD.{column} IS NOT NEW.{column}' for column in columns.split(',')) + ')')
            when = (' WHEN ' + ' AND '.join(conditions)) if conditions else ''
            conn.execute(f"""CREATE TRIGGER IF NOT EXISTS metrics_snapshot_{table}_{operation.lower()}
                AFTER {event} ON {table}{when} BEGIN
                UPDATE metrics_snapshot_version SET version=version+1 WHERE singleton=1;
            END""")
