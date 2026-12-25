<!-- Add-ons: extra sentences an email gets ONLY when the job asks for that area.
     Each line: the areas a post must ask for, then the fact written as a sentence that reads well on its own:
     what it is (in plain words), what you did, then the before -> after. Claude picks at most 2 per email (what the
     post stresses most comes first), one sentence each, keeping the numbers.
     Every fact here must also be true in profile.md. Edit, add or remove lines freely: new drafts use them. -->
- Scale, performance, optimization, large data, high-volume pipelines: I built the platform's streamed export pipeline, which cut 1.1M-row exports from 10-15 minutes to about 2.5. / I replaced N+1 queries with batched PostgreSQL operations and caching, which cut access provisioning for 100K users and 3.7M permission mappings from about an hour to under 15 minutes.
- Queues, background jobs, scheduling, cron, BullMQ, async processing: I built a BullMQ job-scheduling platform that runs the product's recurring background jobs, timezone-aware and with crash recovery.
- System design, architecture, multi-tenant, distributed or scalable services: the platform I work on is a central data-collection service that several internal apps share, serving 1M+ unique users.
- Caching, Redis: I added Redis caching with explicit invalidation for the platform's form metadata.
- GenAI, LLMs, AI agents, tool calling, AI-native products: I built an internal LLM-powered Jira assistant (OpenAI Agents SDK) with tool calling over ~20 Jira APIs; it answers PM questions in plain English, with numbers computed in code, not by the LLM.
- RAG, vector databases, embeddings, semantic search, LangChain: I built a RAG document Q&A system (LangChain, Qdrant, FastAPI, Redis queue workers) that answers only from retrieved text, with page citations.
- Python, FastAPI: the RAG Q&A service is Python and FastAPI, with LLM calls on Redis queue workers so the API never blocks.
- Analytics, dashboards, reporting: I set up analytics that are precomputed every 30 minutes, so dashboards stay fast under load.
- Workflow engines, rules engines, graphs: I built a conditional question-flow engine on a directed acyclic graph, with cycle detection.
- Full stack, React, frontend: React.js, Redux and React Query on the frontend; built admin and coach dashboards.
- MongoDB in depth (schema design, aggregation, indexing): MongoDB Certified Associate Developer.
- DSA, problem solving, competitive programming: 600+ LeetCode problems solved.
- Docker, Kubernetes, containers: Docker, and Kubernetes fundamentals.
