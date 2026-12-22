# Your saved answers

Some forms ask questions that Jobright leaves blank. Put your own answers in candidate-confirmed.json and the bot will use them on the questions it recognizes.

```powershell
Copy-Item candidate-confirmed.example.json candidate-confirmed.json
```

Only enter answers that are true for you: they go to employers. Leave anything you are unsure about as `""` or `null` and the bot will not use it. The file is ignored by git. The bot checks it when a run starts and reports mistakes.

| Setting | What to enter | Where it is used |
|---|---|---|
| school | Name as shown in school dropdowns | "What school do you currently attend"; falls back to Other |
| highest_completed_degree | Exact dropdown wording, for a degree you have finished | "What is your highest level of education completed?" |
| gpa | Such as "3.7" | Fields asking for current GPA |
| current_city | City name only, such as "Austin" | City fields |
| summer_2027_start_date | YYYY-MM-DD, such as "2027-05-24" | "When are you available to start an internship"; a May 2027 date also selects the summer 2027 option on some Greenhouse forms |
| willing_to_relocate_boston | true fills Yes; false is left for you | Roles based in a Boston office |
| currently_holds_opt | true fills Yes; false is left for you | Whether you currently hold OPT work authorization |
| active_interviews_or_offers_affecting_timeline | false fills No; true is left for you | "Are you currently interviewing" |
| listed_export_regions_citizen_or_permanent_resident | false fills No; true is left for you | Citizenship or permanent residence in the export-restricted countries listed on the form |
| spouse_or_child_government_employment_last_5_years | false fills No; true is left for you | Immediate family government employment. Read the form's definition of family first |
| tesla_summer_2027_duration_months | 1 to 7, where 7 means 7 or more | Tesla internship length |
| tesla_summer_2027_full_time | true or false | Tesla full-time availability |
| tesla_summer_2027_thesis_required | true or false | Tesla thesis or report question |

Write true, false and null without quotes. If a form's degree dropdown does not contain your exact wording, that application stops with an error; clear the setting or change the wording before retrying.
