"""Model package. Resolves the cross-module forward references between
design.py (DesignBrief) and seo.py (TrendBrief) once both are loaded, since
the SEO Agent's per-listing input and the Design Concept Agent's input
reference each other's types (see BLUEPRINT.md §5)."""

from src.models import design, seo  # noqa: F401,E402

design.DesignConceptInput.model_rebuild(_types_namespace={"TrendBrief": seo.TrendBrief})
seo.PerListingSeoInput.model_rebuild(_types_namespace={"DesignBrief": design.DesignBrief})
