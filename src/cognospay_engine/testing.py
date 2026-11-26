"""Test helpers for code that integrates the engine: no network, no Safaricom.

    from cognospay_engine.testing import FakeGateway, stk_callback_body

    gw = FakeGateway()
    engine = PaymentEngine(gw, callback_secret="x" * 24)
    ...
    engine.handle_stk_callback(session, stk_callback_body(checkout_id, amount=100))
"""


class FakeGateway:
    """Stands in for :class:`~cognospay_engine.DarajaClient`. Every outbound call is recorded in
    ``stk`` / ``b2b`` / ``queries``; the answers are plain attributes you can script."""

    def __init__(self):
        self.stk, self.b2b, self.queries = [], [], []
        self.stk_result = {"CheckoutRequestID": "ws_CO_mock"}
        self.query_result = {"ResultCode": "0"}
        self.b2b_result = {"ResponseCode": "0", "ConversationID": "AG_1"}
        self.b2c_calls, self.reversals, self.c2b_registered, self.c2b_simulated = [], [], [], []
        self.b2c_result = None          # None = accept (echoes the originator id); or set any dict / None-answer below
        self.b2c_no_answer = False      # True = simulate a timeout (ambiguous)
        self.reverse_result = None
        self.reverse_no_answer = False

    def stk_push(self, phone, amount, account_ref, transaction_desc):
        self.stk.append((phone, amount, account_ref))
        return self.stk_result

    def query_transaction(self, checkout_request_id):
        self.queries.append(checkout_request_id)
        return self.query_result

    def b2b_till(self, amount, till_number, account_ref):
        self.b2b.append(("till", amount, till_number, account_ref))
        return self.b2b_result

    def b2b_paybill(self, amount, destination_shortcode, account_ref):
        self.b2b.append(("paybill", amount, destination_shortcode, account_ref))
        return self.b2b_result

    def _accept(self, prefix, n, originator):
        return {"ResponseCode": "0", "ResponseDescription": "Accept the service request successfully.",
                "ConversationID": f"AG_{prefix}_{n}", "OriginatorConversationID": originator}

    def b2c(self, amount, phone, command_id, originator_conversation_id, remarks="", occasion=""):
        self.b2c_calls.append((amount, phone, command_id, originator_conversation_id))
        if self.b2c_no_answer:
            return None
        return self.b2c_result or self._accept("B2C", len(self.b2c_calls), originator_conversation_id)

    def reverse(self, transaction_id, amount, remarks="", occasion=""):
        self.reversals.append((transaction_id, amount))
        if self.reverse_no_answer:
            return None
        return self.reverse_result or self._accept("REV", len(self.reversals), f"orig-rev-{len(self.reversals)}")

    def c2b_register_urls(self, response_type="Completed"):
        self.c2b_registered.append(response_type)
        return {"OriginatorCoversationID": "7619-37765134-1", "ResponseCode": "0", "ResponseDescription": "success"}

    def c2b_simulate(self, amount, msisdn, bill_ref, command_id="CustomerPayBillOnline"):
        self.c2b_simulated.append((amount, msisdn, bill_ref, command_id))
        return {"ResponseCode": "0", "ResponseDescription": "Accept the service request successfully."}


def stk_callback_body(checkout_request_id, amount=100, code=0, receipt="RCP123", phone=None,
                      desc="The service request is processed successfully."):
    """A Safaricom STK result in the exact shape Daraja posts. ``code != 0`` is a failure
    (1032 = cancelled by the user). ``amount=None`` omits the Amount item."""
    cb = {"CheckoutRequestID": checkout_request_id, "ResultCode": code, "ResultDesc": desc}
    if code == 0:
        items = [{"Name": "MpesaReceiptNumber", "Value": receipt}]
        if amount is not None:
            items.insert(0, {"Name": "Amount", "Value": amount})
        if phone:
            items.append({"Name": "PhoneNumber", "Value": int(phone)})
        cb["CallbackMetadata"] = {"Item": items}
    return {"Body": {"stkCallback": cb}}


def b2b_result_body(conversation_id, code=0, receipt="B2BRCP", desc="The service request is processed successfully.",
                    originator_id=None):
    """A Safaricom result in the shape Daraja posts to a ResultURL. The same envelope is used for
    B2B, B2C and reversal results."""
    r = {"ResultType": 0, "ResultCode": code, "ResultDesc": desc, "ConversationID": conversation_id,
         "TransactionID": receipt,
         "ResultParameters": {"ResultParameter": [{"Key": "TransactionReceipt", "Value": receipt}]}}
    if originator_id:
        r["OriginatorConversationID"] = originator_id
    return {"Result": r}


result_body = b2b_result_body      # B2C and reversal results share the envelope


def c2b_confirmation_body(trans_id="RKTQDM7W6S", amount=100, bill_ref="INV-1", msisdn="25470****149",
                          shortcode="600638", first_name="John", last_name="Doe"):
    """A Safaricom C2B confirmation (customer paid your paybill/till)."""
    return {"TransactionType": "Pay Bill", "TransID": trans_id, "TransTime": "20261122063845",
            "TransAmount": f"{float(amount):.2f}", "BusinessShortCode": str(shortcode), "BillRefNumber": bill_ref,
            "InvoiceNumber": "", "OrgAccountBalance": "5000.00", "ThirdPartyTransID": "", "MSISDN": msisdn,
            "FirstName": first_name, "MiddleName": "", "LastName": last_name}
