"""Answer-first wire fixtures. Saved run answers must stay flat."""


def wire_responses(answers, explanation="Fixture evidence."):
    return {"responses": {item_id: {"answer": answer, "explanation": explanation}
                          for item_id, answer in answers.items()}}
