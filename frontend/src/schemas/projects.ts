import * as z from "zod";

export const ProjectCreateRequest = z.object({
  name: z.string().trim().min(1, "Give the project a name."),
  description: z.string(),
});

export const Project = z.object({
  id: z.uuid(),
  name: z.string().min(1),
  description: z.string(),
});

export const ProjectList = z.array(Project);
