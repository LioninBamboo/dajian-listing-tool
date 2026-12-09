import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import urllib3
from .ebay_client import EbayClient

# Suppress InsecureRequestWarning 
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


def _create_trading_session():
    """Create a requests session with retry + verify=False for Trading API."""
    session = requests.Session()
    session.verify = False
    session.trust_env = False
    retry_strategy = Retry(
        total=5,
        connect=5,
        backoff_factor=2,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["POST"],
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry_strategy)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session

class EbayTradingClient:
    """
    eBay Trading API Client (XML-based)
    Used for legacy operations like creating listings with inline policies.
    """
    
    ENDPOINTS = {
        "sandbox": "https://api.sandbox.ebay.com/ws/api.dll",
        "production": "https://api.ebay.com/ws/api.dll"
    }
    
    def __init__(self, ebay_client: EbayClient):
        self.ebay_client = ebay_client
        self.env = ebay_client.env
        self.endpoint = self.ENDPOINTS[self.env]
        self.session = _create_trading_session()
        
    def _build_headers(self, call_name: str) -> dict:
        """Build headers for Trading API"""
        from src.utils.trading_call_meter import record_trading_call

        record_trading_call(call_name)
        token = self.ebay_client.get_oauth_token()
        
        return {
            "X-EBAY-API-SESSION-CERTIFICATE": f"{self.ebay_client.app_id};{self.ebay_client.dev_id};{self.ebay_client.cert_id}",
            "X-EBAY-API-COMPATIBILITY-LEVEL": "967",
            "X-EBAY-API-CALL-NAME": call_name,
            "X-EBAY-API-SITEID": "0",  # EBAY_US
            "X-EBAY-API-IAF-TOKEN": token, # OAuth token
            "Content-Type": "text/xml"
        }

    def call(self, call_name: str, payload_xml_body: str, site_id: str | None = None) -> str:
        """
        Make a Trading API call
        
        Args:
            call_name: e.g., 'AddFixedPriceItem'
            payload_xml_body: The XML body INSIDE the Request tag. 
                              (e.g. <Item>...</Item>)
            site_id: Trading SiteID. None keeps the header default (0 = eBay US).
                     eBay Motors parts listings use 100.
                              
        Returns:
            Response XML string
        """
        
        xml_request = f"""<?xml version="1.0" encoding="utf-8"?>
<{call_name}Request xmlns="urn:ebay:apis:eBLBaseComponents">
    <ErrorLanguage>en_US</ErrorLanguage>
    <WarningLevel>High</WarningLevel>
    {payload_xml_body}
</{call_name}Request>"""

        headers = self._build_headers(call_name)
        if site_id is not None and str(site_id).strip() != "":
            headers["X-EBAY-API-SITEID"] = str(site_id).strip()
        
        response = self.session.post(
            self.endpoint,
            headers=headers,
            data=xml_request.encode('utf-8'),
            timeout=60,
        )
        
        # Simple error check (requests level)
        response.raise_for_status()
        
        return response.text

    def get_item(self, item_id: str, site_id: str | None = None) -> str:
        """
        Get Item Details
        """
        xml_payload = f"""
            <ItemID>{item_id}</ItemID>
            <DetailLevel>ReturnAll</DetailLevel>
        """
        return self.call("GetItem", xml_payload, site_id=site_id)

    def revise_item(self, item_id: str, xml_body: str) -> str:
        """
        Revise an existing fixed price item.
        
        Args:
            item_id: The eBay Item ID to revise.
            xml_body: The XML content INSIDE the <Item> tag. 
                      e.g. <Quantity>5</Quantity><StartPrice>19.99</StartPrice>
        """
        payload = f"""
            <Item>
                <ItemID>{item_id}</ItemID>
                {xml_body}
            </Item>
        """
        return self.call("ReviseFixedPriceItem", payload)

    def end_item(self, item_id: str, reason: str = "NotAvailable") -> str:
        """
        End a fixed price item.
        
        Args:
            item_id: eBay Item ID
            reason: EndingReasonCodeType (NotAvailable, Incorrect, OtherListingError, etc.)
        """
        payload = f"""
            <ItemID>{item_id}</ItemID>
            <EndingReason>{reason}</EndingReason>
        """
        return self.call("EndFixedPriceItem", payload)

    def get_active_listings(self, page: int = 1, limit: int = 20, site_id: str | None = None) -> str:
        """
        Get all active listings using GetMyeBaySelling.
        Returns XML response string.
        """
        payload = f"""
            <ActiveList>
                <Sort>TimeLeft</Sort>
                <Pagination>
                    <EntriesPerPage>{limit}</EntriesPerPage>
                    <PageNumber>{page}</PageNumber>
                </Pagination>
            </ActiveList>
            <DetailLevel>ReturnAll</DetailLevel>
        """
        return self.call("GetMyeBaySelling", payload, site_id=site_id)

    def get_sold_listings(
        self,
        page: int = 1,
        limit: int = 200,
        duration_days: int = 60,
        site_id: str | None = None,
    ) -> str:
        """Recent sales via GetMyeBaySelling SoldList.

        Completed sell-throughs leave ActiveList. DurationInDays max is 60.
        """
        payload = f"""
            <SoldList>
                <DurationInDays>{int(duration_days)}</DurationInDays>
                <Include>true</Include>
                <Pagination>
                    <EntriesPerPage>{int(limit)}</EntriesPerPage>
                    <PageNumber>{int(page)}</PageNumber>
                </Pagination>
            </SoldList>
            <DetailLevel>ReturnAll</DetailLevel>
        """
        return self.call("GetMyeBaySelling", payload, site_id=site_id)
