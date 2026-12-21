<!-- Add-ons: extra sentences an email gets ONLY when the job asks for that area.
     Each line: the areas a post must ask for, then the facts. Claude picks at most 3 per email (what the post
     stresses most comes first), one sentence each, keeping the numbers.
     Every fact here must also be true in profile.md. Edit, add or remove lines freely: new drafts use them. -->
- Scale, performance, optimization, large data, high-volume pipelines: streamed exports of 1.1M rows went from 10-15 minutes to about 2.5 minutes (MongoDB aggregation cursor to Google Cloud Storage); batched PostgreSQL operations and caching cut access provisioning for 100K users and 3.7M permission mappings from about an hour to under 15 minutes.
- Queues, background jobs, scheduling, cron, BullMQ, async processing: built a configurable BullMQ job-scheduling platform for recurring background jobs, timezone-aware, with MongoDB-backed crash recovery.
- System design, architecture, multi-tenant, distributed or scalable services: the multi-tenant platform is a centralized data-collection service used by several internal apps, with 1M+ unique users.
- Caching, Redis: Redis caching with explicit invalidation for form metadata.
- GenAI, LLMs, AI agents, tool calling, AI-native products: built an internal LLM-powered Jira assistant (OpenAI Agents SDK) with tool calling over ~20 Jira APIs; it answers PM questions in plain English, with numbers computed in code, not by the LLM.
- RAG, vector databases, embeddings, semantic search, LangChain: built a RAG document Q&A system (LangChain, Qdrant, FastAPI, Redis queue workers) that answers only from retrieved text, with page citations.
- Python, FastAPI: the RAG Q&A service is Python and FastAPI, with LLM calls on Redis queue workers so the API never blocks.
- Analytics, dashboards, reporting: scheduled analytics materialization every 30 minutes keeps dashboards fast under load.
- Workflow engines, rules engines, graphs: a conditional question-flow engine on a directed acyclic graph, with cycle detection.
- Full stack, React, frontend: React.js, Redux and React Query on the frontend; built admin and coach dashboards.
- MongoDB in depth (schema design, aggregation, indexing): MongoDB Certified Associate Developer.
- DSA, problem solving, competitive programming: 600+ LeetCode problems solved.
- Docker, Kubernetes, containers: Docker, and Kubernetes fundamentals.
