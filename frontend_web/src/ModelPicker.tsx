import { useEffect, useRef, useState } from "react";
import { Check, Cpu } from "lucide-react";
import type { ModelCatalog } from "./api";

interface Props {
  catalog: ModelCatalog | null;
  model: string;
  disabled: boolean;
  onChange: (model: string) => void;
}

export function ModelPicker({ catalog, model, disabled, onChange }: Props) {
  const [open, setOpen] = useState(false);
  const root = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const label = catalog?.models.find((item) => item.id === model)?.label ?? "Server default";
  const expanded = open && !disabled && !!catalog;

  useEffect(() => {
    if (!expanded) return;
    const dismiss = (event: PointerEvent) => {
      if (!root.current?.contains(event.target as Node)) setOpen(false);
    };
    document.addEventListener("pointerdown", dismiss);
    return () => document.removeEventListener("pointerdown", dismiss);
  }, [expanded]);

  function close() {
    setOpen(false);
    trigger.current?.focus();
  }

  return (
    <div ref={root} className="model-picker"
      onBlur={(event) => { if (!event.currentTarget.contains(event.relatedTarget)) setOpen(false); }}
      onKeyDown={(event) => { if (expanded && event.key === "Escape") close(); }}>
      <button ref={trigger} type="button" className="filter-button" disabled={disabled || !catalog}
        aria-label={`Choose model, current model: ${label}`} title={`Choose model · ${label}`}
        aria-expanded={expanded} aria-controls={expanded ? "model-options" : undefined}
        onClick={() => setOpen(!open)}>
        <Cpu size={19} />
      </button>
      {expanded && <div id="model-options" className="model-options" role="group" aria-label="Chat model">
        <strong>Chat model</strong>
        {catalog.models.map((item) => (
          <button key={item.id} type="button" aria-pressed={item.id === model}
            onClick={() => { onChange(item.id); close(); }}>
            {item.label}{item.id === model && <Check size={16} aria-hidden="true" />}
          </button>
        ))}
      </div>}
    </div>
  );
}
