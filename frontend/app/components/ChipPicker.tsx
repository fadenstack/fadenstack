/**
 * Several items picked from a list (roles, groups, people): each picked item a chip with a remove button,
 * and a search field that offers the rest. Takes the place of a long list of checkboxes.
 */
import Autocomplete, { createFilterOptions } from "@mui/material/Autocomplete";
import Box from "@mui/material/Box";
import Chip from "@mui/material/Chip";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";

export interface PickerOption {
  id: string;
  label: string;
  /** A second line in the list, such as what a role is for or where a group sits; searched too. */
  hint?: string | null;
  /** Shown but not pickable, such as an archived group. */
  disabled?: boolean;
}

export interface ChipPickerProps {
  label: string;
  options: PickerOption[];
  /** The ids picked, in the order they were picked. */
  value: string[];
  onChange: (ids: string[]) => void;
  /** What the list says when the search matches nothing. */
  noOptionsText: string;
  placeholder?: string;
  helperText?: string;
  disabled?: boolean;
  /** Marks the field for tests and the guided tour. */
  name?: string;
}

const filter = createFilterOptions<PickerOption>({ stringify: (o) => `${o.label} ${o.hint ?? ""}` });

export function ChipPicker({
  label,
  options,
  value,
  onChange,
  noOptionsText,
  placeholder,
  helperText,
  disabled,
  name,
}: ChipPickerProps) {
  const byId = new Map(options.map((o) => [o.id, o]));
  // A picked id the list no longer has still shows, so it can be removed.
  const picked = value.map((id) => byId.get(id) ?? { id, label: id });

  return (
    <Autocomplete<PickerOption, true, false, false>
      multiple
      disableCloseOnSelect
      filterSelectedOptions
      options={options}
      value={picked}
      disabled={disabled}
      filterOptions={filter}
      getOptionLabel={(o) => o.label}
      getOptionDisabled={(o) => Boolean(o.disabled)}
      isOptionEqualToValue={(a, b) => a.id === b.id}
      noOptionsText={noOptionsText}
      onChange={(_, next) => onChange(next.map((o) => o.id))}
      renderOption={(props, option) => {
        const { key, ...rest } = props;
        return (
          <li key={key} {...rest}>
            <Box sx={{ minWidth: 0 }}>
              <Typography variant="body2">{option.label}</Typography>
              {option.hint && (
                <Typography variant="caption" color="text.secondary" sx={{ display: "block" }}>
                  {option.hint}
                </Typography>
              )}
            </Box>
          </li>
        );
      }}
      renderValue={(values, getItemProps) =>
        values.map((option, index) => {
          const { key, ...itemProps } = getItemProps({ index });
          return <Chip key={key} size="small" label={option.label} {...itemProps} />;
        })
      }
      renderInput={(params) => (
        <TextField
          {...params}
          size="small"
          label={label}
          placeholder={placeholder}
          helperText={helperText}
          inputProps={{ ...params.inputProps, "data-picker": name }}
        />
      )}
    />
  );
}
