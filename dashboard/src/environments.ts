/** 환경은 설치 설정의 관제 네임스페이스다(TARGET_NAMESPACES). 순수 모듈(React 없음). */
const NAMESPACE = /^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$/;
/** URL에서 받은 환경 필터 값. 네임스페이스 이름 형식이 아니면 전체('')로 둔다. 실제 허용 여부는 서버가 판단한다. */
export const environmentFilter = (raw: string | null | undefined): string => raw && NAMESPACE.test(raw) ? raw : '';
