import type { ReactElement } from "react";
import { FileCsvIcon, FileJsonIcon, FileTextIcon } from "../shell/icons";
import { AvroIcon, DeltaIcon, OrcIcon, ParquetIcon } from "../shell/techIcons";
import { BrandIcon } from "./BrandIcon";

/** Contorno de folha dos ícones lisos de arquivo (mesmo desenho de `FileTextIcon`/`FileJsonIcon`). */
const FILE_SHEET = "M7 4Q7 3 8 3H20L26 9V28Q26 29 25 29H8Q7 29 7 28ZM20 3V9H26";

/** Arquivo de código (`.sql`, `.py`, `.yaml`/`.yml`): folha com `</>`; herda `currentColor`. */
function FileCodeIcon({ size = 14 }: { size?: number }) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 32 32"
      fill="none"
      stroke="currentColor"
      strokeWidth={2}
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      focusable="false"
    >
      <path d={FILE_SHEET} />
      <path d="M13 15L10 19L13 23M20 15L23 19L20 23M17.6 13.5L15.4 24.5" strokeWidth={1.8} />
    </svg>
  );
}

/** Ícone de um arquivo pela extensão; `null` quando o formato não tem ícone próprio. */
export function fileFormatIcon(ext: string): ReactElement | null {
  switch (ext) {
    case "parquet":
      return <BrandIcon icon={ParquetIcon} />;
    case "avro":
      return <BrandIcon icon={AvroIcon} />;
    case "orc":
      return <BrandIcon icon={OrcIcon} />;
    case "csv":
    case "tsv":
    case "psv":
      return <FileCsvIcon size={14} />;
    case "json":
    case "jsonl":
    case "ndjson":
      return <FileJsonIcon size={14} />;
    case "txt":
      return <FileTextIcon size={14} />;
    case "sql":
    case "py":
    case "yaml":
    case "yml":
      return <FileCodeIcon size={14} />;
    case "delta":
      return <BrandIcon icon={DeltaIcon} />;
    default:
      return null;
  }
}
