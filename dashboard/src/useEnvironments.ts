import { usePolling } from './usePolling';

type Status = { target_namespaces?: string[]; historical_namespaces?: string[] };

/** 목록 필터에 쓰는 네임스페이스: 지금 관제하는 곳과 과거 기록만 남은 곳. */
export function useEnvironments(): string[] {
  const { data } = usePolling<Status>('/status', 300_000);
  return [...new Set([...(data?.target_namespaces ?? []), ...(data?.historical_namespaces ?? [])])];
}
