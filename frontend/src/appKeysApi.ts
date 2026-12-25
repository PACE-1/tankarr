import { request } from "./api";
import type { AppKey, AppKeyList, AppKeyScope } from "./types";

/** Apart from `api`, which every page loads at the start. */
export const appKeysApi = {
  list: () => request<AppKeyList>("/api/auth/keys"),
  create: (name: string, scopes: AppKeyScope[]) =>
    request<AppKey & { key: string }>("/api/auth/keys", { method: "POST", body: JSON.stringify({ name, scopes }) }),
  remove: (id: number) => request<void>(`/api/auth/keys/${id}`, { method: "DELETE" }),
};
