from fastapi import FastAPI, APIRouter, HTTPException, UploadFile, File, Depends, Header
from fastapi.responses import JSONResponse
from dotenv import load_dotenv
from starlette.middleware.cors import CORSMiddleware
from motor.motor_asyncio import AsyncIOMotorClient
import os
import logging
from pathlib import Path
from pydantic import BaseModel, Field, ConfigDict, EmailStr
from typing import List, Optional, Dict, Any
import uuid
from datetime import datetime, timezone, timedelta
import jwt
from passlib.context import CryptContext
import io
from PIL import Image
import easyocr
import json
from emergentintegrations.llm.chat import LlmChat, UserMessage
import random

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / '.env')

# MongoDB connection
mongo_url = os.environ['MONGO_URL']
client = AsyncIOMotorClient(mongo_url)
db = client[os.environ['DB_NAME']]

# JWT & Password hashing
JWT_SECRET = os.environ.get('JWT_SECRET', 'your-super-secret-jwt-key')
JWT_ALGORITHM = "HS256"
pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

# Initialize EasyOCR reader (English)
reader = easyocr.Reader(['en'])

# Create the main app without a prefix
app = FastAPI()

# Create a router with the /api prefix
api_router = APIRouter(prefix="/api")

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# ============ MODELS ============

class UserRegister(BaseModel):
    name: str
    email: EmailStr
    password: str

class UserLogin(BaseModel):
    email: EmailStr
    password: str

class User(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    name: str
    email: EmailStr
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

class TokenResponse(BaseModel):
    token: str
    user: User

class ExtractedItem(BaseModel):
    name: str
    quantity: Optional[str] = None
    price: Optional[float] = None
    category: Optional[str] = None

class PlatformPrice(BaseModel):
    platform: str
    price: float
    url: Optional[str] = None
    savings: float

class ItemWithPrices(BaseModel):
    name: str
    category: str
    original_price: float
    platform_prices: List[PlatformPrice]
    best_price: float
    max_savings: float

class Bill(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    user_id: str
    upload_date: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    total_amount: float
    items: List[ExtractedItem]
    status: str = "completed"

class BillAnalysis(BaseModel):
    bill: Bill
    items_with_prices: List[ItemWithPrices]
    total_savings_potential: float

class ShoppingListItem(BaseModel):
    name: str
    category: str
    estimated_price: float
    quantity: str

class ShoppingList(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    user_id: str
    budget: float
    items: List[ShoppingListItem]
    total_estimated: float
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

class SpendingInsights(BaseModel):
    total_spending: float
    category_breakdown: Dict[str, float]
    monthly_trend: List[Dict[str, Any]]
    top_categories: List[Dict[str, Any]]

# ============ HELPER FUNCTIONS ============

def hash_password(password: str) -> str:
    return pwd_context.hash(password)

def verify_password(plain_password: str, hashed_password: str) -> bool:
    return pwd_context.verify(plain_password, hashed_password)

def create_access_token(data: dict) -> str:
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + timedelta(days=7)
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, JWT_SECRET, algorithm=JWT_ALGORITHM)

async def get_current_user(authorization: Optional[str] = Header(None)) -> str:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Not authenticated")
    
    token = authorization.split(" ")[1]
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
        user_id: str = payload.get("user_id")
        if user_id is None:
            raise HTTPException(status_code=401, detail="Invalid token")
        return user_id
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token expired")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Invalid token")

async def categorize_items_with_llm(items: List[Dict[str, Any]]) -> List[ExtractedItem]:
    """Use LLM to categorize and structure extracted items"""
    try:
        llm_key = os.environ.get('EMERGENT_LLM_KEY')
        chat = LlmChat(
            api_key=llm_key,
            session_id=f"categorization-{uuid.uuid4()}",
            system_message="You are a smart shopping assistant. Your job is to categorize grocery and shopping items accurately."
        ).with_model("openai", "gpt-4o")
        
        prompt = f"""
The following items were extracted from a shopping bill:
{json.dumps(items, indent=2)}

Please categorize each item into one of these categories: Dairy, Snacks, Beverages, Cleaning, Personal Care, Electronics, Groceries, Fruits & Vegetables, Meat & Seafood, Bakery, Frozen Foods, Other.

Also clean up the item names (remove extra spaces, fix spelling if obvious).

Return ONLY a JSON array with this structure:
[
  {{"name": "cleaned item name", "quantity": "extracted quantity", "price": price_as_number, "category": "category"}}
]

Do not include any explanation, just the JSON array.
"""
        
        message = UserMessage(text=prompt)
        response = await chat.send_message(message)
        
        # Parse LLM response
        response_text = response.strip()
        if response_text.startswith("```json"):
            response_text = response_text[7:]
        if response_text.endswith("```"):
            response_text = response_text[:-3]
        response_text = response_text.strip()
        
        categorized = json.loads(response_text)
        return [ExtractedItem(**item) for item in categorized]
    
    except Exception as e:
        logger.error(f"LLM categorization failed: {e}")
        # Fallback: return items with default category
        return [
            ExtractedItem(
                name=item.get('name', 'Unknown'),
                quantity=item.get('quantity'),
                price=item.get('price'),
                category="Other"
            )
            for item in items
        ]

def get_mock_prices(item_name: str, original_price: float) -> List[PlatformPrice]:
    """Generate mock price comparison data for demo"""
    platforms = ['Amazon', 'Flipkart', 'Meesho']
    prices = []
    
    for platform in platforms:
        # Generate price variation (85% to 105% of original)
        variation = random.uniform(0.85, 1.05)
        platform_price = round(original_price * variation, 2)
        savings = round(original_price - platform_price, 2)
        
        prices.append(PlatformPrice(
            platform=platform,
            price=platform_price,
            url=f"https://{platform.lower()}.com/search?q={item_name.replace(' ', '+')}",
            savings=savings
        ))
    
    return sorted(prices, key=lambda x: x.price)

# ============ ROUTES ============

@api_router.post("/auth/register", response_model=TokenResponse)
async def register(user_data: UserRegister):
    # Check if user exists
    existing = await db.users.find_one({"email": user_data.email})
    if existing:
        raise HTTPException(status_code=400, detail="Email already registered")
    
    # Create user
    user_dict = User(
        name=user_data.name,
        email=user_data.email
    ).model_dump()
    
    user_dict['password_hash'] = hash_password(user_data.password)
    user_dict['created_at'] = user_dict['created_at'].isoformat()
    
    await db.users.insert_one(user_dict)
    
    # Create token
    token = create_access_token({"user_id": user_dict['id']})
    
    # Remove password hash from response
    del user_dict['password_hash']
    user_dict['created_at'] = datetime.fromisoformat(user_dict['created_at'])
    
    return TokenResponse(
        token=token,
        user=User(**user_dict)
    )

@api_router.post("/auth/login", response_model=TokenResponse)
async def login(credentials: UserLogin):
    # Find user
    user = await db.users.find_one({"email": credentials.email})
    if not user or not verify_password(credentials.password, user['password_hash']):
        raise HTTPException(status_code=401, detail="Invalid credentials")
    
    # Create token
    token = create_access_token({"user_id": user['id']})
    
    # Remove password hash
    del user['password_hash']
    if isinstance(user['created_at'], str):
        user['created_at'] = datetime.fromisoformat(user['created_at'])
    
    return TokenResponse(
        token=token,
        user=User(**user)
    )

@api_router.get("/auth/me", response_model=User)
async def get_me(user_id: str = Depends(get_current_user)):
    user = await db.users.find_one({"id": user_id}, {"_id": 0, "password_hash": 0})
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    
    if isinstance(user['created_at'], str):
        user['created_at'] = datetime.fromisoformat(user['created_at'])
    
    return User(**user)

@api_router.post("/bills/upload", response_model=BillAnalysis)
async def upload_bill(
    file: UploadFile = File(...),
    user_id: str = Depends(get_current_user)
):
    try:
        # Read image
        contents = await file.read()
        image = Image.open(io.BytesIO(contents))
        
        # Convert PIL image to numpy array for EasyOCR
        import numpy as np
        image_array = np.array(image)
        
        # Perform OCR
        logger.info("Performing OCR...")
        result = reader.readtext(image_array)
        
        # Extract text
        extracted_text = " ".join([text for (bbox, text, prob) in result])
        logger.info(f"Extracted text: {extracted_text}")
        
        # Parse items using LLM
        raw_items = []
        lines = [text.strip() for (bbox, text, prob) in result if text.strip()]
        
        # Simple parsing: look for patterns like "Item Rs.Price" or "Item 100"
        for i, line in enumerate(lines):
            # Try to extract price
            price_match = None
            for word in line.split():
                try:
                    # Remove currency symbols
                    clean_word = word.replace('Rs.', '').replace('₹', '').replace(',', '')
                    price = float(clean_word)
                    if 10 <= price <= 10000:  # Reasonable price range
                        price_match = price
                        break
                except:
                    continue
            
            if price_match:
                # Try to get item name (previous line or first part of current line)
                item_name = line.split()[0] if ' ' in line else (lines[i-1] if i > 0 else line)
                raw_items.append({
                    "name": item_name,
                    "price": price_match,
                    "quantity": "1"
                })
        
        # If no items found, create demo items
        if not raw_items:
            raw_items = [
                {"name": "Milk", "price": 60.0, "quantity": "1L"},
                {"name": "Bread", "price": 40.0, "quantity": "1"},
                {"name": "Eggs", "price": 80.0, "quantity": "12"},
            ]
        
        # Categorize with LLM
        categorized_items = await categorize_items_with_llm(raw_items)
        
        # Calculate total
        total_amount = sum(item.price or 0 for item in categorized_items)
        
        # Get price comparisons
        items_with_prices = []
        for item in categorized_items:
            if item.price:
                platform_prices = get_mock_prices(item.name, item.price)
                best_price = min(p.price for p in platform_prices)
                max_savings = item.price - best_price
                
                items_with_prices.append(ItemWithPrices(
                    name=item.name,
                    category=item.category or "Other",
                    original_price=item.price,
                    platform_prices=platform_prices,
                    best_price=best_price,
                    max_savings=max_savings
                ))
        
        # Create bill
        bill = Bill(
            user_id=user_id,
            total_amount=total_amount,
            items=categorized_items
        )
        
        # Save to database
        bill_dict = bill.model_dump()
        bill_dict['upload_date'] = bill_dict['upload_date'].isoformat()
        await db.bills.insert_one(bill_dict)
        
        # Calculate total savings
        total_savings = sum(item.max_savings for item in items_with_prices)
        
        return BillAnalysis(
            bill=bill,
            items_with_prices=items_with_prices,
            total_savings_potential=total_savings
        )
        
    except Exception as e:
        logger.error(f"Bill upload error: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to process bill: {str(e)}")

@api_router.get("/bills", response_model=List[Bill])
async def get_bills(user_id: str = Depends(get_current_user)):
    bills = await db.bills.find({"user_id": user_id}, {"_id": 0}).sort("upload_date", -1).to_list(100)
    
    for bill in bills:
        if isinstance(bill['upload_date'], str):
            bill['upload_date'] = datetime.fromisoformat(bill['upload_date'])
    
    return [Bill(**bill) for bill in bills]

@api_router.get("/insights", response_model=SpendingInsights)
async def get_insights(user_id: str = Depends(get_current_user)):
    bills = await db.bills.find({"user_id": user_id}, {"_id": 0}).to_list(100)
    
    if not bills:
        return SpendingInsights(
            total_spending=0,
            category_breakdown={},
            monthly_trend=[],
            top_categories=[]
        )
    
    # Calculate totals
    total_spending = sum(bill['total_amount'] for bill in bills)
    
    # Category breakdown
    category_breakdown = {}
    for bill in bills:
        for item in bill.get('items', []):
            category = item.get('category', 'Other')
            price = item.get('price', 0)
            category_breakdown[category] = category_breakdown.get(category, 0) + price
    
    # Monthly trend (last 6 months)
    monthly_trend = []
    for i in range(6):
        month_date = datetime.now(timezone.utc) - timedelta(days=30*i)
        month_name = month_date.strftime("%b %Y")
        # Mock data for demo
        monthly_trend.insert(0, {
            "month": month_name,
            "spending": round(total_spending / 6 + random.uniform(-500, 500), 2)
        })
    
    # Top categories
    top_categories = [
        {"category": cat, "amount": amt, "percentage": round((amt/total_spending)*100, 1)}
        for cat, amt in sorted(category_breakdown.items(), key=lambda x: x[1], reverse=True)[:5]
    ]
    
    return SpendingInsights(
        total_spending=total_spending,
        category_breakdown=category_breakdown,
        monthly_trend=monthly_trend,
        top_categories=top_categories
    )

@api_router.post("/shopping-list/generate", response_model=ShoppingList)
async def generate_shopping_list(
    budget: float,
    user_id: str = Depends(get_current_user)
):
    try:
        # Get user's purchase history
        bills = await db.bills.find({"user_id": user_id}, {"_id": 0}).sort("upload_date", -1).limit(5).to_list(5)
        
        # Collect frequently bought items
        item_frequency = {}
        for bill in bills:
            for item in bill.get('items', []):
                name = item.get('name')
                if name:
                    item_frequency[name] = item_frequency.get(name, 0) + 1
        
        # Use LLM to generate shopping list
        llm_key = os.environ.get('EMERGENT_LLM_KEY')
        chat = LlmChat(
            api_key=llm_key,
            session_id=f"shopping-list-{uuid.uuid4()}",
            system_message="You are a smart shopping assistant that helps create budget-friendly shopping lists."
        ).with_model("openai", "gpt-4o")
        
        history_context = json.dumps(list(item_frequency.keys())[:10]) if item_frequency else "[]"
        
        prompt = f"""
Create a monthly shopping list for a budget of ₹{budget}.

User's frequently purchased items: {history_context}

Generate a practical shopping list with essential items. Return ONLY a JSON array:
[
  {{"name": "item name", "category": "category", "estimated_price": price, "quantity": "qty"}}
]

Categories: Dairy, Snacks, Beverages, Cleaning, Personal Care, Groceries, Fruits & Vegetables, Meat & Seafood, Bakery, Frozen Foods.
Keep total under budget. No explanation, just JSON.
"""
        
        message = UserMessage(text=prompt)
        response = await chat.send_message(message)
        
        # Parse response
        response_text = response.strip()
        if response_text.startswith("```json"):
            response_text = response_text[7:]
        if response_text.endswith("```"):
            response_text = response_text[:-3]
        response_text = response_text.strip()
        
        items_data = json.loads(response_text)
        items = [ShoppingListItem(**item) for item in items_data]
        
        total_estimated = sum(item.estimated_price for item in items)
        
        # Create shopping list
        shopping_list = ShoppingList(
            user_id=user_id,
            budget=budget,
            items=items,
            total_estimated=total_estimated
        )
        
        # Save to database
        list_dict = shopping_list.model_dump()
        list_dict['created_at'] = list_dict['created_at'].isoformat()
        await db.shopping_lists.insert_one(list_dict)
        
        return shopping_list
        
    except Exception as e:
        logger.error(f"Shopping list generation error: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to generate list: {str(e)}")

@api_router.get("/shopping-lists", response_model=List[ShoppingList])
async def get_shopping_lists(user_id: str = Depends(get_current_user)):
    lists = await db.shopping_lists.find({"user_id": user_id}, {"_id": 0}).sort("created_at", -1).to_list(10)
    
    for lst in lists:
        if isinstance(lst['created_at'], str):
            lst['created_at'] = datetime.fromisoformat(lst['created_at'])
    
    return [ShoppingList(**lst) for lst in lists]

# Include the router in the main app
app.include_router(api_router)

app.add_middleware(
    CORSMiddleware,
    allow_credentials=True,
    allow_origins=os.environ.get('CORS_ORIGINS', '*').split(','),
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.on_event("shutdown")
async def shutdown_db_client():
    client.close()
