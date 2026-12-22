import { Checkbox } from "@/design-system/forms/Checkbox"

export function McpToolInheritance({
  value,
  onChange,
  isDisabled,
}: {
  value: boolean
  onChange: (enabled: boolean) => void
  isDisabled?: boolean
}) {
  return (
    <div className="flex flex-col gap-1">
      <Checkbox isSelected={value} onChange={onChange} isDisabled={isDisabled}>
        Automatically expose new tools
      </Checkbox>
      <p className="text-caption">
        After the first successful listing, Otari adds newly discovered tools
        without review. Tools you left unchecked stay hidden. Access rules still
        apply.
      </p>
    </div>
  )
}
