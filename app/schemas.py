from typing import Literal

from pydantic import BaseModel, Field


class Point(BaseModel):
    lat: float = Field(ge=-85, le=85)  # Redis GEO latitude limit
    lng: float = Field(ge=-180, le=180)


class Item(BaseModel):
    name: str = Field("item", max_length=200)
    qty: int = Field(1, ge=1, le=100)
    price: float = Field(0, ge=0, le=100_000)


class NewOrder(BaseModel):
    restaurant_id: str
    items: list[Item] = Field(default_factory=list, max_length=100)
    total: float | None = Field(None, gt=0, le=10_000_000)
    delivery_location: Point | None = None


class StatusChange(BaseModel):
    status: Literal["ACCEPTED", "READY", "PICKED_UP", "DELIVERED", "CANCELLED"]


class Register(BaseModel):
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$", max_length=200)
    password: str = Field(min_length=8, max_length=200)
    role: Literal["customer", "restaurant", "rider"]
    location: Point | None = None


class Login(BaseModel):
    email: str
    password: str = Field(max_length=200)


class Actors(BaseModel):
    riders: int = Field(0, ge=0, le=1000)
    restaurants: int = Field(0, ge=0, le=1000)
    customers: int = Field(0, ge=0, le=1000)
    near: Point
    rider_capacity: int = Field(2, ge=1, le=10)


class Question(BaseModel):
    question: str = Field(min_length=1, max_length=1000)
    order_id: str | None = None
