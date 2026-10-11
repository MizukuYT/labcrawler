# Справочник HTTP API (авто-сгенерирован из OpenAPI)

Полная спецификация: [`openapi.json`](openapi.json); интерактивная — `/api/docs` на работающем координаторе.

| Метод | Путь | Группа |
|---|---|---|
| `GET` | `/api/agent/package` | ops |
| `GET` | `/api/agent/rollout` | ops |
| `POST` | `/api/agent/rollout` | ops |
| `GET` | `/api/audit` | audit |
| `POST` | `/api/auth/login` | auth |
| `POST` | `/api/auth/logout` | auth |
| `GET` | `/api/auth/me` | auth |
| `GET` | `/api/cluster` | ops |
| `GET` | `/api/health` |  |
| `GET` | `/api/jobs` | jobs |
| `POST` | `/api/jobs` | jobs |
| `GET` | `/api/jobs/{job_id}` | jobs |
| `GET` | `/api/jobs/{job_id}/events` | jobs |
| `GET` | `/api/jobs/{job_id}/insights` | ops |
| `GET` | `/api/jobs/{job_id}/items` | jobs |
| `PATCH` | `/api/jobs/{job_id}/live` | jobs |
| `POST` | `/api/jobs/{job_id}/pause` | jobs |
| `POST` | `/api/jobs/{job_id}/restart` | jobs |
| `POST` | `/api/jobs/{job_id}/resume` | jobs |
| `POST` | `/api/jobs/{job_id}/retry-failed` | jobs |
| `POST` | `/api/jobs/{job_id}/servers` | jobs |
| `PATCH` | `/api/jobs/{job_id}/servers/{name}` | jobs |
| `POST` | `/api/jobs/{job_id}/start` | jobs |
| `POST` | `/api/jobs/{job_id}/stop` | jobs |
| `GET` | `/api/me/quota` | ops |
| `GET` | `/api/notifications` | ops |
| `GET` | `/api/notifications/channels` | ops |
| `POST` | `/api/notifications/channels` | ops |
| `PATCH` | `/api/notifications/channels/{cid}` | ops |
| `DELETE` | `/api/notifications/channels/{cid}` | ops |
| `POST` | `/api/notifications/channels/{cid}/test` | ops |
| `GET` | `/api/quotas/default` | ops |
| `PUT` | `/api/quotas/default` | ops |
| `GET` | `/api/traces` | ops |
| `GET` | `/api/traces/{trace_id}` | ops |
| `GET` | `/api/users` | ops |
| `PUT` | `/api/users/{user_id}/quota` | ops |
| `GET` | `/api/workers` | workers |
| `POST` | `/api/workers/register` | workers |
| `GET` | `/api/workers/{worker_id}` | workers |
| `PATCH` | `/api/workers/{worker_id}` | workers |
| `POST` | `/api/workers/{worker_id}/check` | workers |
| `POST` | `/api/workers/{worker_id}/complete` | workers |
| `POST` | `/api/workers/{worker_id}/deploy` | workers |
| `POST` | `/api/workers/{worker_id}/fail` | workers |
| `POST` | `/api/workers/{worker_id}/heartbeat` | workers |
| `POST` | `/api/workers/{worker_id}/lease` | workers |
| `GET` | `/api/workers/{worker_id}/metrics` | workers |
| `POST` | `/api/workers/{worker_id}/progress` | workers |
| `POST` | `/api/workers/{worker_id}/reconcile` | workers |
| `POST` | `/api/workers/{worker_id}/replicas` | workers |
| `POST` | `/api/workers/{worker_id}/rotate-token` | workers |
