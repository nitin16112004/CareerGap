"""Check the configured providers with fictional data during deployment."""

import re

from .rag import RagDocument, RoadmapGenerationRequest, create_embedding, generate_roadmap


def main() -> None:
    try:
        embedding = create_embedding("Synthetic learner: Frontend Developer studying TypeScript and REST APIs.")
        print(f"Embedding smoke check passed: dimensions={len(embedding.embedding)}", flush=True)
        response = generate_roadmap(RoadmapGenerationRequest(
            target_role="Frontend Developer",
            current_skills=["JavaScript"],
            missing_skills=["TypeScript"],
            duration_weeks=1,
            documents=[RagDocument(
                id="typed-api-practice",
                title="Practice consuming a typed API",
                category="learning_resource",
                content="Define a TypeScript interface and render a fictional API response.",
            )],
        ))
        print(f"Roadmap smoke check passed: weeks={len(response.roadmap.weeks)}", flush=True)
    except Exception as error:
        status = re.search(r"HTTP (\d{3})", str(error))
        print(
            f"AI smoke check failed: error={type(error).__name__} status={status[1] if status else 'unknown'}",
            flush=True,
        )
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
