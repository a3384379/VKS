export const evolutionPath = (project: string) =>
  `/api/v5/projects/${encodeURIComponent(project)}/graph-evolution`;
