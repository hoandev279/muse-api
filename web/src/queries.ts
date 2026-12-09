import { useQuery } from "@tanstack/react-query";
import { api } from "./api";
import type { AssetProject, Meta, ProjectAsset, Runtime } from "./types";

export function useMeta() {
  return useQuery({ queryKey: ["meta"], queryFn: () => api.get<Meta>("/ui-api/meta"), staleTime: Infinity });
}

export function useRuntime() {
  return useQuery({ queryKey: ["runtime"], queryFn: () => api.get<Runtime>("/ui-api/runtime") });
}

export function useMe() {
  return useQuery({
    queryKey: ["me"],
    queryFn: () => api.get<{ username: string }>("/ui-api/me"),
    staleTime: Infinity,
  });
}

export function useAssetProjects() {
  return useQuery({
    queryKey: ["asset-projects"],
    queryFn: async () => (await api.get<{ projects: AssetProject[] }>("/ui-api/asset-projects")).projects,
  });
}

export function useProjectAssets(projectId: string | null) {
  return useQuery({
    queryKey: ["assets", projectId],
    enabled: Boolean(projectId),
    queryFn: async () =>
      (await api.get<{ assets: ProjectAsset[] }>(`/ui-api/asset-projects/${projectId}/assets`)).assets,
  });
}
