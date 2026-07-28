export function resolveTemplateStepText(
  currentValue: string,
  previousAppliedValue: string,
  nextTemplateValue: string,
) {
  if (!currentValue || (previousAppliedValue && currentValue === previousAppliedValue)) {
    return nextTemplateValue;
  }
  return currentValue;
}
